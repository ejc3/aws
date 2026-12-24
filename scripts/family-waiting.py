"""family-waiting: does something in Family's key directory wait for a person, and until when? (family-outside-waiting.tf)

CloudWatch's alarms speak once when they begin. A case that waits for a person needs more than that, so this looks every hour and tells the owner,
by the way of Family's other outside alarms (mail and Telegram):
  - once a day, as long as anything is on: how many cases wait, by which day somebody has to decide, and which alarms are still on;
  - within the hour, when there are more cases than at the last look, when the day has come nearer than was told, or when a number says something new or stops coming.
What was told stands in one parameter. A run that fails is made up for by the next, and a parameter that can't be read means told again,
in every run until it can be, and never kept quiet. A number that stops twice in a day is told once.
If all is well it sends nothing. An alarm of its own tells when this stops looking.

It reads the state of the alarms in this account, and in the account of the key copies the one log into which the directory writes a line each minute, with a
role that can read that log and nothing else. The line has the numbers under "ending". Of a line only the names below are used, and only as numbers: nothing else
of it is sent or logged. What can't be read is said, and never counts as none. No message names a household, a person or an id.

  {"test": true}  sends one message whatever it finds, marked as a test.
"""

import datetime
import json
import math
import os

UTC = datetime.timezone.utc
WAITING, DAYS, RAN, PROMISE = "EndingWaiting", "EndingDecideDays", "EndingRunSeconds", "EndingPromiseDays"
BROKEN = "EndingBroken"
# What else calls for a person: from which value on, and what is said then.
OTHERS = {
    BROKEN: (1, "Something that was promised to be deleted wasn't deleted in time. A person has to look why."),
    "EndingUnreachedGone": (1, "An account was deleted although no mail had reached its owner and nobody had decided."),
    "MailsNoContact": (1, "Mails are being held back because the address that a person reads is missing."),
}
# There as long as the job is on, so one that is missing is a fault. EndingDecideDays is missing if no case has a day, EndingPromiseDays if no deletion is late, and the last two of OTHERS if there
# is nothing to say or the mails are off: of those the last word of a day counts, however old.
ALWAYS = {
    WAITING: "How many cases wait for a person isn't known: the directory has said no number for 15 minutes. That doesn't mean none.",
    RAN: "Whether the job that carries out deletions still runs isn't known.",
    BROKEN: "Whether everything was deleted that was promised isn't known.",
}
LASTING = ("EndingUnreachedGone", "MailsNoContact")
STREAM = "directory"
STILL = 24 * 3600  # seconds without a run of the job to its end
RECENT = datetime.timedelta(minutes=15)
DAY = datetime.timedelta(days=1)


def numbers_of(message):
    """The numbers in one line, by the names that are known here. A line without them, or one that doesn't read, has none."""
    try:
        given = json.loads(message)["ending"]
        return {name: given[name] for name in (WAITING, DAYS, RAN, PROMISE, *OTHERS)
                if type(given.get(name)) in (int, float) and abs(given[name]) < 1e9 and (given[name] >= 0 or name in (DAYS, PROMISE))}
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {}


def numbers(logs, group, now):
    """The newest value of each number in the last day, with the time at which CloudWatch took the line in: the other time is the writer's own. Of
    the numbers that say how it is now, only what the newest line with numbers has counts: a day that it doesn't have is gone."""
    lines, more = [], {}  # the oldest first, as AWS gives them
    while True:
        page = logs.get_log_events(logGroupName=group, logStreamName=STREAM, startTime=int((now - DAY).timestamp() * 1000), startFromHead=False, **more)
        lines = page["events"] + lines
        if page["nextBackwardToken"] == more.get("nextToken"):
            break
        more = {"nextToken": page["nextBackwardToken"]}
    found = {}
    for one in reversed(sorted(lines, key=lambda one: (one["ingestionTime"], one["timestamp"]))):
        at, given, newest = one["ingestionTime"], numbers_of(one["message"]), not found
        for name, value in given.items():
            if name not in found and (newest or name in LASTING):
                found[name] = (datetime.datetime.fromtimestamp(at / 1000, UTC), value)
    return found


def decide_by(found):
    """The soonest day by which somebody has to decide, or None if no case has one. The directory counts whole UTC days from the day it wrote the line."""
    at, left = found.get(DAYS, (None, None))
    return None if at is None else at.astimezone(UTC).date() + datetime.timedelta(days=math.floor(left))


def by_when(day, now):
    if day is None:
        return "By which day isn't known, so please look today."
    said, today = f"{day.day} {day:%B %Y}", now.astimezone(UTC).date()
    if day < today:
        return f"The day by which somebody had to decide was {said}: please look now."
    return f"Somebody has to decide {'today, on' if day == today else 'by'} {said} (UTC), for the most urgent one."


def of_the_numbers(found, now):
    """What the directory's numbers say: a line for the owner by what it is about, how many cases wait, and by which day."""
    fresh = {name: one for name, one in found.items() if now - one[0] <= RECENT}
    lines = {f"no {name}": says for name, says in ALWAYS.items() if name not in fresh}
    cases, day = None, decide_by(fresh)
    if WAITING in fresh:
        cases = math.ceil(fresh[WAITING][1])
        if cases > 0:
            lines["cases"] = f"{cases} {'case waits' if cases == 1 else 'cases wait'} for a person. {by_when(day, now)}"
            if day is None:
                lines["no day"] = ""  # nothing to add to that line, but new if a day was there before
    if RAN in fresh and fresh[RAN][1] > STILL:
        lines["still"] = "The job that carries out deletions hasn't run to its end for more than a day."
    if PROMISE in fresh and fresh[PROMISE][1] <= 1:
        over = fresh[PROMISE][1] < 0
        lines["promise over" if over else "promise"] = "A deletion may not have been carried out, and the time in which a person can still confirm it is " + ("over." if over else "running out.")
    for name, (from_, says) in OTHERS.items():
        if name in found and found[name][1] >= from_:
            at = found[name][0].astimezone(UTC)
            lines[name] = says + ("" if name in fresh else f" That was last said on {at.day} {at:%B at %H:%M} UTC, and nothing since.")
    return lines, cases, day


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
    """For one environment: what the numbers say, how many cases, by which day, what the alarms say, and whether everything could be read."""
    lines, cases, day, alarms, read = {}, None, None, [], True
    if site["numbers"]:
        try:
            lines, cases, day = of_the_numbers(numbers(there(site), site["log"], now), now)
        except Exception as error:  # the message says so, and the daily one again
            print(json.dumps({"waiting": "the numbers can't be read", "site": site["name"], "error": type(error).__name__}))
            read = False
            lines = {"unread": "The directory's numbers can't be read, so whether a case waits for a person isn't known."}
    try:
        alarms = of_the_alarms(here, site["alarms"])
    except Exception as error:
        print(json.dumps({"waiting": "the alarms can't be read", "site": site["name"], "error": type(error).__name__}))
        read = False
        alarms = ["Which alarms are on can't be read."]
    return lines, cases, day, alarms, read


def due(now, daily_at):
    """When the last daily message was due."""
    at = now.replace(hour=daily_at, minute=0, second=0, microsecond=0)
    return at if at <= now else at - DAY


def remembered(state, name, now):
    """What was told of one environment, or nothing if that isn't what this function writes."""
    told = state.get(name)
    try:
        good = told["daily"] <= now.isoformat() and type(told["cases"]) is int and isinstance(told["about"], list) and all(isinstance(one, str) for one in told["about"]) and (told["day"] is None or isinstance(told["day"], str))
    except (KeyError, TypeError):
        good = False
    return told if good else {}


def is_new(told, lines, cases, day):
    """Whether the numbers say something that wasn't told since the last daily message. An alarm's own message has told of the alarm."""
    nearer = "cases" in lines and day is not None and (told.get("day") is None or day.isoformat() < told["day"])
    return bool(set(lines) - set(told.get("about", []))) or (cases or 0) > told.get("cases", 0) or nearer


def run(event, sites, daily_at, now, here, there, send, memory):
    """memory: how to read what was told, and how to write it."""
    test, unread = isinstance(event, dict) and event.get("test") is True, []
    try:
        state = memory[0]()
        state = state if isinstance(state, dict) else {}
    except Exception as error:
        print(json.dumps({"waiting": "what was told can't be read", "error": type(error).__name__}))
        state, unread = {}, ["what was told"]
    for site in sites:
        name = site["name"]
        lines, cases, day, alarms, read = look(site, here, there, now)
        unread += [] if read else [name]
        told = remembered(state, name, now)
        daily = told.get("daily", "") < due(now, daily_at).isoformat()
        said = [*filter(None, lines.values()), *alarms]
        print(json.dumps({"waiting": "looked", "site": name, "lines": len(said), "daily": daily}))
        tell = bool(said) and daily or is_new(told, lines, cases, day)
        if test or tell:
            well = "Nothing waits for a person." if site["numbers"] else "No alarm is on. How many cases wait isn't read here yet."
            send(f"{'TEST: ' if test else ''}Family {name}: {'something needs a person' if said else 'nothing needs a person'}",
                 "\n".join([*(["This is a test of the daily message. What follows is what is there now."] if test else []), *(said or [well]),
                            *(["This comes every day until it's settled."] if said else [])]))
        if test:  # and the real one still comes
            continue
        before = [] if daily else told.get("about", [])
        state[name] = {
            "daily": now.isoformat() if daily else told["daily"],
            "about": sorted({*before, *lines}),
            "cases": told.get("cases", 0) if cases is None else cases,  # as last seen, so that one more is told
            # only one that stood in a message, and kept while a case waits, so that one that comes and goes isn't news each time
            "day": day.isoformat() if day and "cases" in lines else None if cases == 0 else told.get("day"),
        }
        if state[name] != told:
            try:
                memory[1](state)  # after it was sent: rather twice than not at all
            except Exception as error:  # and the next environment is looked at all the same
                print(json.dumps({"waiting": "what was told can't be kept", "site": name, "error": type(error).__name__}))
                unread.append(f"what was told of {name}")
    if unread:  # after everything was sent: a run like this isn't a clean one, and the alarm goes by that
        raise RuntimeError(f"not everything could be read or kept: {', '.join(unread)}")


def handler(event, context=None):
    import boto3

    store, name = boto3.client("ssm"), os.environ["TOLD"]

    def there(site):
        given = boto3.client("sts").assume_role(RoleArn=site["role"], RoleSessionName="family-waiting", DurationSeconds=900)["Credentials"]
        return boto3.client("logs", aws_access_key_id=given["AccessKeyId"], aws_secret_access_key=given["SecretAccessKey"], aws_session_token=given["SessionToken"])

    def send(subject, message):
        boto3.client("sns").publish(TopicArn=os.environ["TOPIC"], Subject=subject, Message=message)

    memory = (lambda: json.loads(store.get_parameter(Name=name)["Parameter"]["Value"]),
              lambda state: store.put_parameter(Name=name, Type="String", Overwrite=True, Value=json.dumps(state)))
    run(event, json.loads(os.environ["SITES"]), int(os.environ["DAILY_AT"]), datetime.datetime.now(UTC), boto3.client("cloudwatch"), there, send, memory)
