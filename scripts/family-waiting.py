"""family-waiting: does something in Family's key directory wait for a person, and until when? (family-outside-waiting.tf)

CloudWatch's alarms speak once when they begin. A case that waits for a person needs more than that, so this looks every hour and tells the owner,
by the way of Family's other outside alarms (mail and Telegram):
  - once a day, as long as anything is on: how many cases wait, by which day somebody has to decide, and which alarms are still on;
  - within the hour, when there are more cases than at the last look, or more that were asked for again or are held since a restore, when the last day by which somebody has to decide is three days away, has come or has passed, when the day has come nearer than was told, or when a number says something new or stops coming: the job has
    stopped, something is overdue, or the directory's mails don't go out.
What was told stands in one parameter. A run that fails is made up for by the next, and a parameter that can't be read means told again,
in every run until it can be, and never kept quiet. A number that stops twice in a day is told once.
If all is well it sends nothing. An alarm of its own tells when this stops looking.

It reads the state of the alarms in this account, and in the account of the key copies the one log into which the directory writes a line each minute, with a
role that can read that log and nothing else. The line has the numbers under "ending". Of a line only the names below are used, and only as numbers: nothing else
of it is sent or logged. What can't be read is said, and never counts as none. No message names a household, a person or an id.

  {"test": true}  sends one message whatever it finds, marked as a test.
  {"test": true, "site": "staging", "line": "<a line as the directory writes it>"}  takes that line in place of the log's, for that environment alone. So what can't be made to happen yet, such as a
                  case that waits, is still seen to arrive once. Nobody but the directory may write into its log. Nothing of a test is remembered.
"""

import datetime
import json
import math
import os

UTC = datetime.timezone.utc
WAITING, DAYS, RAN, MAILS = "EndingWaiting", "EndingDecideDays", "EndingRunSeconds", "MailsOn"
BROKEN, STOPPED, LATE, GONE = "EndingBroken", "EndingStopped", "EndingLate", "EndingUnreachedGone"
HELD, MAILS_LATE = "MailsNoContact", "MailsLate"
LACKING, WRONG, BACK = "LocksLacking", "LocksWrong", "LocksBack"
AGAIN = "EndingAgain"  # asked for once more, after one of us had held it until it was called off. Back to 0 once one of us has said that they looked, or it's over.
HELD_BACK, HELD_DAYS = "EndingHeld", "EndingHeldDays"  # deletions that a restore holds until somebody decides, and how long ago the oldest was asked for
ASKED, WOULD = "EndingAsked", "EndingWould"  # in place of all the job's own, as long as it is off: what it would carry out one day, and what of that is due
# What else calls for a person: from which value on, and what is said then.
OTHERS = {
    BROKEN: (1, "Something that was promised to be deleted wasn't deleted in time. A person has to look why."),
    STOPPED: (1, "The job that carries out deletions has stopped by itself. A person has to look before it goes on."),
    LATE: (1, "Something has been due for deletion for more than a day, and nobody's word is missing."),
    GONE: (1, "An account was deleted although no mail had reached its owner and nobody had decided."),
    HELD: (1, "Mails are being held back because the address that a person reads is missing."),
    MAILS_LATE: (1, "The directory's mails don't go out: one has been due for more than an hour. Whoever asked for a deletion may not know of it, and the days to stop it run."),
    BACK: (1, "A deleted key's lock is back in a lock table ({} in all). What was deleted could be opened. Please look now: dolphin-labs docs/family/KEY-COPIES.md, \"A lock that came back\"."),
    LACKING: (1, "One of the two tables with the locks on Family's keys has lost most of them. Everything still opens by the other one, but it has to be filled again: somebody has to start that (README, \"Family key locks\")."),
    WRONG: (1, "Something is wrong with the locks on Family's keys: {} of them aren't as they should be in the two tables, or nobody has compared them for two days. A person has to look; the key service's log says where."),
}
# There as long as the job is on, and as long as the mails are, so one that is missing is a fault. EndingDecideDays is missing if no case has a day.
OF_THE_JOB = {
    WAITING: "How many cases wait for a person isn't known. That doesn't mean none.",
    AGAIN: "Whether something that one of us had held was asked for again isn't known.",
    RAN: "Whether the job that carries out deletions still runs isn't known.",
    BROKEN: "Whether everything was deleted that was promised isn't known.",
    STOPPED: "Whether the job that carries out deletions has stopped isn't known.",
    LATE: "Whether something is overdue for deletion isn't known.",
}
OF_THE_MAILS = {
    HELD: "Whether mails are being held back isn't known.",
    MAILS_LATE: "Whether the directory's mails go out isn't known.",
}
ALWAYS = {
    LACKING: "Whether both tables with the locks on Family's keys are whole isn't known.",
    WRONG: "Whether the two tables with the locks on Family's keys agree isn't known.",
    BACK: "Whether a deleted key's lock is back in a lock table isn't known.",
}
LINE = "line"  # when the newest line with numbers came
LASTING = (GONE,)  # of a day ago at most, and it isn't there while the mails are off
STREAM = "directory"
LAST_DAYS = 3  # so many days before the last one it calls anew, whatever was told before; then on the day itself, and once it has passed
STILL = 24 * 3600  # seconds without a run of the job to its end
RECENT = datetime.timedelta(minutes=15)
DAY = datetime.timedelta(days=1)


def numbers_of(message):
    """The numbers in one line, by the names that are known here, or None if it doesn't say how the job and the mails stand."""
    try:
        given = json.loads(message)["ending"]
        return {name: given[name] for name in (DAYS, *OTHERS, WAITING, AGAIN, HELD_BACK, HELD_DAYS, RAN, MAILS, ASKED, WOULD)
                if type(given.get(name)) in (int, float) and abs(given[name]) < 1e9 and (given[name] >= 0 or name == DAYS)}
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def numbers(logs, group, now):
    """What the newest line with numbers says, with the time at which CloudWatch took the line in: the other time is the writer's own. What that line
    doesn't have is gone, but for the numbers that say what happened in the last day (LASTING)."""
    lines, more = [], {}  # the oldest first, as AWS gives them
    while True:
        page = logs.get_log_events(logGroupName=group, logStreamName=STREAM, startTime=int((now - DAY).timestamp() * 1000), startFromHead=False, **more)
        lines = page["events"] + lines
        if page["nextBackwardToken"] == more.get("nextToken"):
            break
        more = {"nextToken": page["nextBackwardToken"]}
    found = {}
    for one in reversed(sorted(lines, key=lambda one: (one["ingestionTime"], one["timestamp"]))):
        given, newest = numbers_of(one["message"]), not found
        if given is None:
            continue
        for name, value in {LINE: 0, **given}.items():
            if name not in found and (newest or name in LASTING):
                found[name] = (datetime.datetime.fromtimestamp(one["ingestionTime"] / 1000, UTC), value)
    return found


def decide_by(found):
    """The soonest day by which somebody has to decide, or None if no case has one. The directory counts whole UTC days from the day it wrote the line."""
    at, left = found.get(DAYS, (None, None))
    return None if at is None else at.astimezone(UTC).date() + datetime.timedelta(days=math.floor(left))


def by_when(day, now):
    if day is None:
        return "No last day is given for it: it waits until somebody decides, so please look today."  # such as after an outage of the directory's mails
    said, today = f"{day.day} {day:%B %Y}", now.astimezone(UTC).date()
    if day < today:
        return f"The day by which somebody had to decide was {said}: please look now."
    return f"Somebody has to decide {'today, on' if day == today else 'by'} {said} (UTC), for the most urgent one."


def of_the_numbers(found, now, job):
    """What the directory's numbers say: a line for the owner by what it is about, how many cases wait and how many were asked for again, as far as that is known, and by which day. `job`: the job that carries out
    deletions has to be on there, and the mails with it, so that "off" is a fault as well."""
    fresh = {name: one for name, one in found.items() if now - one[0] <= RECENT}
    lines, counts, day = {}, {}, decide_by(fresh)
    if LINE not in fresh:
        lines["no line"] = "The directory hasn't said for 15 minutes how its deletions and its mails stand. How many cases wait isn't known, and that doesn't mean none."
    else:
        runs = any(name in fresh for name in OF_THE_JOB)
        if ASKED in fresh and not runs:
            if job:
                lines["job off"] = "The job that carries out deletions is switched off, and it has to run there."
            if max(fresh[ASKED][1], fresh.get(WOULD, (None, 0))[1]) > 0:
                lines["asked while off"] = f"{math.ceil(fresh[ASKED][1])} requests that the deletion job carries out (deletions, leavings, hand-overs, ends of a role) were asked for while it is off. Already due: {math.ceil(fresh.get(WOULD, (None, 0))[1])}."
        elif job or runs:
            lines.update({f"no {name}": says for name, says in OF_THE_JOB.items() if name not in fresh})
        if runs and not job:  # or it could be switched off later by mistake, and nobody would hear it
            lines["not expected"] = "The job that carries out deletions runs there, and the setting that expects it is still off (job in family-outside-waiting.tf)."
        lines.update({f"no {name}": says for name, says in ALWAYS.items() if name not in fresh})
        if MAILS not in fresh:
            lines[f"no {MAILS}"] = "Whether the directory's mails are switched on isn't known."
        elif fresh[MAILS][1] > 0:
            lines.update({f"no {name}": says for name, says in OF_THE_MAILS.items() if name not in fresh})
            if runs and GONE not in fresh:
                lines[f"no {GONE}"] = "Whether an account was deleted without its owner hearing of it isn't known."
        elif job:
            lines["mails off"] = "The directory's mails are switched off, so whoever asks for a deletion hears nothing."
    if WAITING in fresh:
        counts["cases"] = cases = math.ceil(fresh[WAITING][1])
        if cases > 0:
            lines["cases"] = f"{cases} {'case waits' if cases == 1 else 'cases wait'} for a person. {by_when(day, now)}"
            left = None if day is None else (day - now.astimezone(UTC).date()).days
            if left is not None and left <= LAST_DAYS:
                when, says = ("over", "over") if left < 0 else ("today", "today") if left == 0 else ("near", "near")
                lines[f"last day {when}"] = f"The last day for that is {says}. A deletion that waits for a word needs one before then: please don't leave it."
            if day is None:
                lines["no day"] = ""  # nothing to add to that line, but new if a day was there before
    if AGAIN in fresh:
        counts["again"] = again = math.ceil(fresh[AGAIN][1])
        if again > 0:
            lines["again"] = (f"{again} {'request that one of us had held was' if again == 1 else 'requests that one of us had held were'} made once more. Whoever asked may only have wanted the hold to end, so please look today. "
                              "It doesn't wait for anybody: it's carried out by itself, seven days after it was made at the earliest. "
                              "This comes every day until one of us has said that they've looked: node scripts/hold.mjs seen <what> <id>, in dolphin-labs' services/identity. Which one it is stands in the log.")
    if HELD_BACK in fresh:
        counts["held"] = held = math.ceil(fresh[HELD_BACK][1])
        if held > 0:
            days = f"{math.floor(fresh[HELD_DAYS][1])} days ago" if HELD_DAYS in fresh else "on a day that isn't known"
            lines["held"] = f"{held} {'deletion is' if held == 1 else 'deletions are'} held since a restore, and nothing happens until a person decides each. The oldest was asked for {days}."
    if RAN in fresh and fresh[RAN][1] > STILL:
        lines["still"] = "The job that carries out deletions hasn't run to its end for more than a day."
    for name, (from_, says) in OTHERS.items():
        if name in found and found[name][1] >= from_:
            at = found[name][0].astimezone(UTC)
            lines[name] = says.format(math.ceil(found[name][1])) + ("" if name in fresh else f" That was last said on {at.day} {at:%B at %H:%M} UTC, and nothing since.")
    return lines, counts, day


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


class Given:
    """One line in place of the log, for a test: as if it had come a minute ago."""

    def __init__(self, line, now):
        self.event = {"timestamp": 0, "ingestionTime": int((now - datetime.timedelta(minutes=1)).timestamp() * 1000), "message": line}

    def get_log_events(self, nextToken=None, **_):
        return {"events": [] if nextToken else [self.event], "nextBackwardToken": "end"}


def look(site, here, there, now):
    """For one environment: what the numbers say, how many of what is counted, by which day, what the alarms say, and whether everything could be read."""
    lines, counts, day, alarms, read = {}, {}, None, [], True
    try:
        lines, counts, day = of_the_numbers(numbers(there(site), site["log"], now), now, site["job"])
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
    return lines, counts, day, alarms, read


def due(now, daily_at):
    """When the last daily message was due."""
    at = now.replace(hour=daily_at, minute=0, second=0, microsecond=0)
    return at if at <= now else at - DAY


COUNTED = ("cases", "again", "held")  # one more of either is told within the hour, whatever was told of the others


def remembered(state, name, now):
    """What was told of one environment, or nothing if that isn't what this function writes."""
    told = state.get(name)
    try:
        good = told["daily"] <= now.isoformat() and all(type(told.get(one, 0)) is int for one in COUNTED) and isinstance(told["about"], list) and all(isinstance(one, str) for one in told["about"]) and (told["day"] is None or isinstance(told["day"], str))
    except (KeyError, TypeError):
        good = False
    return told if good else {}


def is_new(told, lines, counts, day):
    """Whether the numbers say something that wasn't told since the last daily message. An alarm's own message has told of the alarm."""
    nearer = "cases" in lines and day is not None and (told.get("day") is None or day.isoformat() < told["day"])
    return bool(set(lines) - set(told.get("about", []))) or any(count > told.get(one, 0) for one, count in counts.items()) or nearer


def run(event, sites, daily_at, now, here, there, send, memory):
    """memory: how to read what was told, and how to write it."""
    test, unread = isinstance(event, dict) and event.get("test") is True, []
    if test and "line" in event:
        if not isinstance(event["line"], str) or event.get("site") not in [site["name"] for site in sites]:
            raise ValueError("a line for a test needs its environment, by its name")
        sites, there = [site for site in sites if site["name"] == event["site"]], lambda _site: Given(event["line"], now)
    try:
        state = memory[0]()
        state = state if isinstance(state, dict) else {}
    except Exception as error:
        print(json.dumps({"waiting": "what was told can't be read", "error": type(error).__name__}))
        state, unread = {}, ["what was told"]
    for site in sites:
        name = site["name"]
        lines, counts, day, alarms, read = look(site, here, there, now)
        unread += [] if read else [name]
        told = remembered(state, name, now)
        daily = told.get("daily", "") < due(now, daily_at).isoformat()
        said = [*filter(None, lines.values()), *alarms]
        print(json.dumps({"waiting": "looked", "site": name, "lines": len(said), "daily": daily}))
        tell = bool(said) and daily or is_new(told, lines, counts, day)
        if test or tell:
            send(f"{'TEST: ' if test else ''}Family {name}: {'something needs a person' if said else 'nothing needs a person'}",
                 "\n".join([*([f"This is a test of the daily message. What follows is {'made up' if 'line' in event else 'what is there now'}."] if test else []), *(said or ["Nothing waits for a person."]),
                            *(["This comes every day until it's settled."] if said and not test else []), f"Sent at {now:%H:%M} UTC on {now.day} {now:%B}.",
                            *([f'Please answer when you see it: "It came, at {now:%H:%M} UTC."'] if test else [])]))
        if test:  # and the real one still comes
            continue
        before = [] if daily else told.get("about", [])
        state[name] = {
            "daily": now.isoformat() if daily else told["daily"],
            "about": sorted({*before, *lines}),
            **{one: counts.get(one, told.get(one, 0)) for one in COUNTED},  # as last seen, so that one more is told
            # only one that stood in a message, and kept while a case waits, so that one that comes and goes isn't news each time
            "day": day.isoformat() if day and "cases" in lines else None if counts.get("cases") == 0 else told.get("day"),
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
