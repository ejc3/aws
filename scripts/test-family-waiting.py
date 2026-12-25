"""scripts/family-waiting.py and family-outside-waiting.tf: a case that waits for a person is told every day, and what can't be read never counts as none.

Offline: python3 -S -B scripts/test-family-waiting.py. With FAMILY_TEST_TERRAFORM and FAMILY_TEST_PLUGINS (terraform, and a folder with the providers) it also applies
the switched-on configuration with made-up providers, which reach nothing.
"""
import contextlib
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import subprocess
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("waiting", ROOT / "scripts/family-waiting.py")
waiting = importlib.util.module_from_spec(spec)
spec.loader.exec_module(waiting)
TF = (ROOT / "family-outside-waiting.tf").read_text()
IDENTITY = (ROOT / "family-outside-identity.tf").read_text()
UTC = datetime.timezone.utc
DAILY = datetime.datetime(2027, 1, 30, 16, 5, tzinfo=UTC)
OTHER_HOUR = DAILY.replace(hour=3)
SITE = {"name": "staging", "job": True, "role": "example-role", "log": "/example/log", "alarms": ["x-not-answering", "x-unwell"]}
MAILS = {"MailsOn": 1, "MailsNoContact": 0, "MailsLate": 0}
LOCKS = {"LocksLacking": 0, "LocksWrong": 0, "LocksBack": 0}
WELL = {**LOCKS, "EndingWaiting": 0, "EndingAgain": 0, "EndingRunSeconds": 60, "EndingBroken": 0, "EndingStopped": 0, "EndingLate": 0, "EndingUnreachedGone": 0, **MAILS}
UNKNOWN = "How many cases wait isn't known, and that doesn't mean none."


class Log:
    """The directory's log. values: number -> value, or (value, minutes ago). One line for each time, and before them one that has other things in it."""

    def __init__(self, values=(), fails=False, lines=()):
        self.values, self.fails, self.lines = dict(values), fails, list(lines)

    def get_log_events(self, logGroupName, logStreamName, startTime, startFromHead, nextToken=None):
        if self.fails:
            raise RuntimeError("AccessDenied example-secret")
        assert (logGroupName, logStreamName, startFromHead) == ("/example/log", "directory", False)
        now = startTime + 24 * 3600 * 1000
        times = {}
        for name, given in self.values.items():
            value, ago = given if isinstance(given, tuple) else (given, 1)
            times.setdefault(ago, {})[name] = value
        events = [(ago, json.dumps({"at": 1, "g": 1, "n": 2, "ending": numbers})) for ago, numbers in times.items()] + self.lines
        events = [{"timestamp": 0, "ingestionTime": now - int(ago * 60000), "message": message} for ago, message in events]
        # the newest page is empty, as AWS may answer, and the last one gives its own token back
        pages = {None: ([], "a"), "a": (events[::2], "b"), "b": (events[1::2], "c"), "c": ([], "c")}
        return {"events": pages[nextToken][0], "nextBackwardToken": pages[nextToken][1], "nextForwardToken": "x"}


class Watch:
    """The alarms."""

    def __init__(self, states=None, fails=False):
        self.states, self.fails = states or {}, fails

    def describe_alarms(self, AlarmNames, AlarmTypes, NextToken=None):
        if self.fails:
            raise RuntimeError("AccessDenied")
        assert AlarmTypes == ["MetricAlarm", "CompositeAlarm"]  # without it, CloudWatch leaves the composite ones out
        if NextToken is None:
            return {"CompositeAlarms": [{"AlarmName": n, "StateValue": self.states.get(n, "OK")} for n in AlarmNames if "answering" in n], "NextToken": "2"}
        return {"MetricAlarms": [{"AlarmName": n, "StateValue": self.states.get(n, "OK")} for n in AlarmNames if "answering" not in n and self.states.get(n) != "gone"]}


class Memory:
    def __init__(self, held="{}", reads=True, writes=True):
        self.held, self.reads, self.writes = held, reads, writes

    def read(self):
        if not self.reads:
            raise RuntimeError("AccessDenied")
        return json.loads(self.held)

    def write(self, state):
        if not self.writes:
            raise RuntimeError("AccessDenied")
        self.held = json.dumps(state)


def told(now=DAILY, cases=0, day=None, about=()):
    """The daily message of that day was looked after, and found this."""
    return Memory(json.dumps({name: {"daily": now.isoformat(), "about": list(about), "cases": cases, "day": day} for name in ("staging", "production")}))


def run(values=None, now=DAILY, states=None, event=None, there=None, here=None, sites=(SITE,), memory=None, sends=True):
    """What is sent, and whether the run was a clean one."""
    sent, out, memory = [], io.StringIO(), memory or Memory()
    there = there or Log(WELL if values is None else values)

    def send(*what):
        if not sends:
            raise RuntimeError("Throttled")
        sent.append(what)

    with contextlib.redirect_stdout(out):
        try:
            waiting.run(event, list(sites), 16, now, here or Watch(states=states), lambda site: there, send, (memory.read, memory.write))
            clean = True
        except RuntimeError:
            clean = False
    run.log = out.getvalue()
    return sent, clean


hours = lambda n: datetime.timedelta(hours=n)


class WaitingTests(unittest.TestCase):
    def test_all_well_sends_nothing(self):
        for now in (DAILY, OTHER_HOUR):
            for memory in (None, told()):
                self.assertEqual(run(now=now, memory=memory), ([], True))

    def test_a_case_is_told_with_how_many_and_the_day(self):
        for left, words in ((4, "Somebody has to decide by 3 February 2027 (UTC), for the most urgent one."), (0, "Somebody has to decide today, on 30 January 2027 (UTC)"),
                            (-2, "The day by which somebody had to decide was 28 January 2027: please look now."), (None, "No last day is given for it: it waits until somebody decides, so please look today.")):
            with self.subTest(left=left):
                ((subject, message),), clean = run({**WELL, "EndingWaiting": 2, **({} if left is None else {"EndingDecideDays": left})})
                self.assertTrue(clean)
                self.assertEqual(subject, "Family staging: something needs a person")
                self.assertIn("2 cases wait for a person. " + words, message)
                self.assertIn("This comes every day until it's settled.", message)
        self.assertIn("1 case waits for a person.", run({**WELL, "EndingWaiting": 1})[0][0][1])
        self.assertIn("1 case waits for a person.", run({**WELL, "EndingWaiting": 0.5})[0][0][1])  # never rounded to none

    def test_once_a_day_and_every_day_until_it_is_settled(self):
        memory, values = Memory(), {**WELL, "EndingWaiting": 1, "EndingDecideDays": 9}
        at, came = DAILY, []
        for hour in range(72):
            day = {**values, "EndingDecideDays": 9 - (at.date() - DAILY.date()).days}
            came += [at] if run(day, now=at, memory=memory)[0] else []
            at += hours(1)
        self.assertEqual(came, [DAILY, DAILY + hours(24), DAILY + hours(48)])
        self.assertEqual(run(now=at, memory=memory)[0], [])

    def test_what_was_asked_for_again_is_told_within_the_hour_and_every_day_until_somebody_looked(self):
        memory, came = Memory(), []
        for hour in range(72):
            again = 0 if hour < 5 else 1 if hour < 30 else 2 if hour < 60 else 0
            sent = run({**WELL, "EndingAgain": again}, now=DAILY + hours(hour), memory=memory)[0]
            came += [(hour, sent[0][1].split(".")[0])] if sent else []
        one, two = "1 request that one of us had held was made once more", "2 requests that one of us had held were made once more"
        self.assertEqual(came, [(5, one), (24, one), (30, two), (48, two)])
        # another one after the first was settled, on the same day; and one that stays is told once until the next day
        memory = Memory()
        self.assertEqual([bool(run({**WELL, "EndingAgain": again}, now=DAILY + hours(hour), memory=memory)[0]) for hour, again in ((1, 1), (2, 1), (3, 0), (4, 1), (5, 1))], [True, False, False, True, False])
        # a number that is missing for a while doesn't count as none: that it isn't known is told, and the same one again isn't news
        memory, gone = Memory(), {k: v for k, v in WELL.items() if k != "EndingAgain"}
        said = [run(given, now=DAILY + hours(hour), memory=memory)[0] for hour, given in ((1, {**WELL, "EndingAgain": 1}), (2, gone), (3, {**WELL, "EndingAgain": 1}))]
        self.assertEqual([bool(one) for one in said], [True, True, False])
        self.assertIn("was asked for again isn't known", said[1][0][1])
        said = run({**WELL, "EndingAgain": 1})[0][0][1]
        self.assertIn("carried out by itself, seven days after it was made at the earliest", said)
        self.assertIn("hold.mjs seen <what> <id>", said)

    def test_a_lock_that_came_back_calls_with_words_of_its_own(self):
        said = run({**WELL, "LocksWrong": 1, "LocksBack": 1})[0][0][1]
        self.assertIn("A deleted key's lock is back in a lock table (1 in all). What was deleted could be opened.", said)
        self.assertIn("1 of them aren't as they should be", said)  # it counts there as well
        self.assertEqual(run({**WELL, "LocksBack": 2}, now=DAILY + hours(3), memory=told())[0][0][1].count("(2 in all)"), 1, "at once, and not only with the daily message")
        self.assertIn("is back in a lock table isn't known", run({k: v for k, v in WELL.items() if k != "LocksBack"})[0][0][1])

    def test_how_many_locks_are_wrong_is_said(self):
        self.assertIn("3 of them aren't as they should be in the two tables", run({**WELL, "LocksWrong": 3})[0][0][1])

    def test_it_calls_anew_three_days_before_the_last_one_on_the_day_and_when_it_has_passed(self):
        memory, came = Memory(), []
        last = (DAILY + hours(24 * 5)).date()
        left = lambda hour: (last - (DAILY + hours(hour)).date()).days
        for hour in range(24 * 7):
            sent = run({**WELL, "EndingWaiting": 1, "EndingDecideDays": left(hour)}, now=DAILY + hours(hour), memory=memory)[0]
            said = sent[0][1] if sent else ""
            came += [(hour, next((word for word in ("near", "today", "over") if f"The last day for that is {word}" in said), None))] if sent else []
        stage = lambda days: "over" if days < 0 else "today" if days == 0 else "near" if days <= 3 else None
        first = [min(hour for hour in range(24 * 7) if stage(left(hour)) == one) for one in ("near", "today", "over")]
        self.assertEqual(came, sorted({(hour, stage(left(hour))) for hour in [24 * day for day in range(7)] + first}))
        self.assertNotIn("The last day for that", run({**WELL, "EndingWaiting": 0, "EndingDecideDays": 1}, event={"test": True})[0][0][1])

    def test_what_a_restore_holds_is_told_every_day_until_each_is_decided(self):
        memory, came = Memory(), []
        for hour in range(72):
            held = 0 if hour < 5 else 3 if hour < 40 else 4 if hour < 60 else 0
            sent = run({**WELL, "EndingHeld": held, **({"EndingHeldDays": 16} if held else {})}, now=DAILY + hours(hour), memory=memory)[0]
            came += [(hour, sent[0][1].split(".")[0])] if sent else []
        three, four = (f"{n} deletions are held since a restore, and nothing happens until a person decides each" for n in (3, 4))
        self.assertEqual(came, [(5, three), (24, three), (40, four), (48, four)])
        self.assertIn("The oldest was asked for 16 days ago.", run({**WELL, "EndingHeld": 1, "EndingHeldDays": 16.9})[0][0][1])
        self.assertIn("1 deletion is held since a restore", run({**WELL, "EndingHeld": 1})[0][0][1])
        self.assertIn("on a day that isn't known", run({**WELL, "EndingHeld": 1})[0][0][1])
        self.assertEqual(run(memory=Memory()), ([], True), "before the directory says it, its absence is no fault")

    def test_a_run_that_fails_is_made_up_for(self):
        for wrong in ({"sends": False}, {}):
            memory, values = told(DAILY - hours(24), cases=2, about=["cases"]), {**WELL, "EndingWaiting": 2}
            if wrong:
                self.assertEqual(run(values, memory=memory, **wrong), ([], False))
            sent, clean = run(values, now=DAILY + hours(1), memory=memory)  # or it never ran at 16:05
            self.assertTrue(clean)
            self.assertIn("2 cases wait", sent[0][1])
            self.assertEqual(run(values, now=DAILY + hours(2), memory=memory)[0], [])
        sent, _ = run(values, now=DAILY + hours(9), memory=told(DAILY - hours(24), cases=2, about=["cases"]))  # after midnight as well
        self.assertEqual(len(sent), 1)

    def test_more_cases_or_a_nearer_day_are_told_within_the_hour(self):
        one = {"cases": 1, "day": "2027-02-05", "about": ["cases"]}
        later = DAILY + hours(1)
        for now_there, memory, comes in (
                ({"EndingWaiting": 3, "EndingDecideDays": 0}, {}, True), ({"EndingWaiting": 1, "EndingDecideDays": 6}, one, False), ({"EndingWaiting": 2, "EndingDecideDays": 6}, one, True),
                ({"EndingWaiting": 1, "EndingDecideDays": 1}, one, True), ({"EndingWaiting": 1, "EndingDecideDays": 8}, one, False), ({"EndingWaiting": 1}, one, True)):
            with self.subTest(there=now_there, told=memory):
                memory = told(**memory)
                self.assertEqual(bool(run({**WELL, **now_there}, now=later, memory=memory)[0]), comes)
                self.assertEqual(run({**WELL, **now_there}, now=later + hours(1), memory=memory)[0], [])
        # one is settled and another comes on the same day
        memory = told(**one)
        run(now=later, memory=memory)
        self.assertEqual(len(run({**WELL, "EndingWaiting": 1}, now=later + hours(1), memory=memory)[0]), 1)

    def test_a_memory_that_cannot_be_kept_hides_no_other_environment(self):
        sent, clean = run({**WELL, "EndingWaiting": 1}, sites=({**SITE, "name": "production"}, SITE), memory=Memory(writes=False))
        self.assertEqual(([subject.split(":")[0] for subject, _ in sent], clean), (["Family production", "Family staging"], False))

    def test_a_memory_of_another_shape_counts_as_none(self):
        good = {"daily": DAILY.isoformat(), "about": ["cases", "no day"], "cases": 1, "day": None}
        values, later = {**WELL, "EndingWaiting": 1}, DAILY + hours(1)
        self.assertEqual(run(values, now=later, memory=Memory(json.dumps({"staging": good}))), ([], True))
        for wrong in ([1], "x", 5, {"daily": 5}, {**good, "daily": (later + hours(9)).isoformat()}, {**good, "cases": "9"}, {**good, "about": "cases"}, {**good, "about": [[1]]}, {**good, "day": 5}, {k: v for k, v in good.items() if k != "about"}):
            with self.subTest(wrong=wrong):
                sent, clean = run(values, now=later, memory=Memory(json.dumps({"staging": wrong})))
                self.assertEqual((len(sent), clean), (1, True))

    def test_a_day_counts_as_told_only_if_it_was(self):
        one, later = {"cases": 2, "day": "2027-02-04", "about": ["cases"]}, DAILY + hours(1)
        memory = told(**one)
        first = run({k: v for k, v in {**WELL, "EndingDecideDays": 1}.items() if k != "EndingWaiting"}, now=later, memory=memory)[0]  # a nearer day, and no count
        self.assertNotIn("31 January", first[0][1])
        self.assertIn("by 31 January 2027", run({**WELL, "EndingWaiting": 2, "EndingDecideDays": 1}, now=later + hours(1), memory=memory)[0][0][1])
        memory = told(**one)  # the day stops coming, and the case is still there
        self.assertIn("No last day is given for it", run({**WELL, "EndingWaiting": 2}, now=later, memory=memory)[0][0][1])
        self.assertEqual(run({**WELL, "EndingWaiting": 2}, now=later + hours(1), memory=memory)[0], [])

    def test_what_was_told_can_be_lost_and_never_keeps_it_quiet(self):
        values = {**WELL, "EndingWaiting": 2}
        for memory in (Memory(reads=False), Memory(held="[]"), Memory(held='{"staging": null}')):
            sent, clean = run(values, now=OTHER_HOUR, memory=memory)
            self.assertEqual((len(sent), clean), (1, memory.reads))
        sent, clean = run(values, memory=Memory(writes=False))  # sent first
        self.assertEqual((len(sent), clean), (1, False))
        self.assertNotIn("cases", json.loads(Memory().held))

    def test_the_day_is_counted_from_when_the_number_was_sent(self):
        late = datetime.datetime(2027, 1, 31, 0, 5, tzinfo=UTC)
        found = {"EndingDecideDays": (late - datetime.timedelta(minutes=10), 1)}  # sent on the 30th, one day left
        self.assertEqual(waiting.decide_by(found), datetime.date(2027, 1, 31))
        self.assertIn("today, on 31 January", waiting.by_when(waiting.decide_by(found), late))

    def test_a_missing_number_is_never_none(self):
        for gone, words in (("EndingWaiting", "How many cases wait for a person isn't known"), ("EndingRunSeconds", "still runs isn't known"), ("EndingBroken", "that was promised isn't known"),
                            ("EndingStopped", "has stopped isn't known"), ("EndingLate", "overdue for deletion isn't known"), ("MailsLate", "mails go out isn't known"), ("MailsNoContact", "held back isn't known"),
                            ("MailsOn", "are switched on isn't known"), ("EndingUnreachedGone", "without its owner hearing of it isn't known"), ("LocksLacking", "are whole isn't known"), ("LocksBack", "is back in a lock table isn't known"), ("LocksWrong", "agree isn't known")):
            for given in ({}, {gone: (0, 16)}, {gone: (0, 600)}):  # it never came, stopped just now, or long ago
                for job in (True, False):  # also before the job is expected: some of its numbers without the others are a fault
                    with self.subTest(gone=gone, given=given, job=job):
                        values, memory, sites = {**{k: v for k, v in WELL.items() if k != gone}, **given}, told(), ({**SITE, "job": job},)
                        self.assertIn(words, run(values, now=DAILY + hours(3), memory=memory, sites=sites)[0][0][1])  # at any time of day
                        self.assertEqual(run(values, now=DAILY + hours(4), memory=memory, sites=sites)[0], [])
                        self.assertIn(words, run(values, now=DAILY + hours(24), memory=memory, sites=sites)[0][0][1])

    def test_what_is_switched_off_is_quiet_and_only_where_it_may_be_off(self):
        off = Log(lines=[(1, json.dumps({"ending": {"MailsOn": 0, **LOCKS}}))])
        self.assertEqual(run(there=off, sites=({**SITE, "job": False},)), ([], True))
        said = run(there=off)[0][0][1]  # the job has to be on there
        self.assertIn("still runs isn't known", said)
        self.assertIn("The directory's mails are switched off", said)
        job = {k: v for k, v in WELL.items() if k not in MAILS and k != "EndingUnreachedGone"}
        said = run({**job, "MailsOn": 0})[0][0][1]  # an end that is carried out needs its mails
        self.assertIn("The directory's mails are switched off, so whoever asks for a deletion hears nothing.", said)
        self.assertNotIn("isn't known", said)
        self.assertEqual(run({**MAILS, **LOCKS}, sites=({**SITE, "job": False},))[0], [], "the mails are on and the job isn't")
        # the job runs and nobody has said that it has to
        said = run(sites=({**SITE, "job": False},))[0][0][1]
        self.assertIn("The job that carries out deletions runs there, and the setting that expects it is still off", said)
        self.assertNotIn("isn't known", said)

    def test_what_was_asked_for_while_the_job_is_off(self):
        """Two numbers in place of the job's own, as dolphin-labs writes them from January 7 on."""
        off = lambda asked, would, **more: {**MAILS, **LOCKS, "EndingAsked": asked, "EndingWould": would, **more}
        quiet = ({**SITE, "job": False},)
        self.assertEqual(run(off(0, 0), sites=quiet), ([], True))
        said = run(off(2, 1), sites=quiet)[0][0][1]
        self.assertIn("2 requests that the deletion job carries out (deletions, leavings, hand-overs, ends of a role) were asked for while it is off. Already due: 1.", said)
        self.assertNotIn("isn't known", said)
        said = run(off(0, 0))[0][0][1]  # where it has to run
        self.assertIn("The job that carries out deletions is switched off, and it has to run there.", said)
        self.assertNotIn("isn't known", said)
        # the job's own numbers beside them: it runs, so they count
        self.assertIn("still runs isn't known", run(off(0, 0, EndingWaiting=0), sites=quiet)[0][0][1])
        self.assertEqual(run({**WELL, "example": 5, "EndingExample": 1})[0], [], "a name that nobody knows here changes nothing")

    def test_a_fault_that_was_said_and_then_nothing_is_still_told(self):
        for since in (WELL, {k: v for k, v in WELL.items() if k not in MAILS} | {"MailsOn": 0}):  # also if the mails went off since
            said = run({**since, "EndingUnreachedGone": (1, 13 * 60)})[0][0][1]
            self.assertIn("nobody had decided", said)
            self.assertIn("That was last said on 30 January at 03:05 UTC, and nothing since.", said)
        old = {k: (v, 13 * 60) for k, v in {**WELL, "MailsLate": 1}.items()}  # no line since then at all
        said = run(old)[0][0][1]
        self.assertIn(UNKNOWN, said)
        self.assertIn("The directory's mails don't go out", said)
        self.assertIn("That was last said on 30 January at 03:05 UTC, and nothing since.", said)

    def test_a_line_that_stops_or_has_no_numbers_is_never_none(self):
        old = {k: (v, 16) for k, v in WELL.items()}
        for lines in ([], [(1, json.dumps({"at": 1, "unanswered": True}))], [(1, json.dumps({"at": 1, "g": 1, "n": 2}))], [(1, "x")], [(1, "[]")], [(1, json.dumps({"ending": None}))], [(1, json.dumps({"ending": [1]}))]):
            for before in ({}, old):
                for job in (True, False):
                    with self.subTest(lines=lines, before=bool(before), job=job):
                        sent, clean = run(there=Log(before, lines=lines), now=DAILY + hours(3), memory=told(), sites=({**SITE, "job": job},))
                        self.assertTrue(clean)
                        self.assertIn(UNKNOWN, sent[0][1])
        for ending in ('{"EndingWaiting": "0", "EndingBroken": false, "EndingRunSeconds": null}', '{"EndingWaiting": NaN, "EndingBroken": -1, "EndingRunSeconds": 1e400}', '{"EndingWaiting": 1' + "0" * 400 + "}", "{}"):
            sent = run(there=Log(old, lines=[(1, '{"ending": %s}' % ending)]), now=DAILY + hours(3), memory=told())[0]
            for words in ("How many cases wait for a person isn't known", "still runs isn't known", "that was promised isn't known", "are switched on isn't known"):
                self.assertIn(words, sent[0][1])

    def test_only_the_newest_line_with_numbers_says_how_it_is_now(self):
        # two minutes ago a case waited until tomorrow; now one waits without a day, and then none
        for now_there, words in (({"EndingWaiting": 1}, "No last day is given for it"), ({"EndingWaiting": 0}, None)):
            line = json.dumps({"ending": {**WELL, **now_there}})
            sent = run(there=Log({"EndingWaiting": (3, 3), "EndingDecideDays": (1, 3), "MailsLate": (1, 3), "EndingBroken": (1, 3)}, lines=[(1, line)]))[0]
            self.assertEqual(bool(sent), words is not None)
            if words:
                self.assertIn(words, sent[0][1])
                self.assertNotIn("deletion", sent[0][1])

    def test_the_line_as_the_directory_writes_it(self):
        """Three lines that dolphin-labs' own test printed on 2026-12-25: all well, a mail that is late, and both switched off. The three numbers on the locks and EndingAgain come with a later release, and are put in here."""
        well, late, off = (
            '{"at":1798194819517,"g":1,"n":29,"confirmed":29,"waiting":0,"since":null,"setOwed":false,"ending":{"EndingRunSeconds":0,"EndingBroken":0,"EndingStopped":0,"EndingLate":0,"EndingWaiting":0,"EndingUnreachedCases":0,"EndingUnreachedGone":0,"MailsOn":1,"MailsNoContact":0,"MailsLate":0}}',
            '{"at":1798194819542,"g":1,"n":30,"confirmed":29,"waiting":1,"since":1798194819530,"setOwed":false,"ending":{"EndingRunSeconds":0,"EndingBroken":0,"EndingStopped":0,"EndingLate":0,"EndingWaiting":0,"EndingUnreachedCases":0,"EndingUnreachedGone":0,"MailsOn":1,"MailsNoContact":0,"MailsLate":1}}',
            '{"at":1798194818412,"g":1,"n":58,"confirmed":58,"waiting":0,"since":null,"setOwed":false,"ending":{"MailsOn":0}}')
        for number in ("LocksLacking", "LocksWrong", "LocksBack"):  # until that release a line without them is a fault: `line` waits for it
            self.assertIn("isn't known", run(there=Log(lines=[(1, well)]))[0][0][1])
        well, late, off = (one.replace('"ending":{', '"ending":{"LocksLacking":0,"LocksWrong":0,"LocksBack":0,').replace('"EndingWaiting":', '"EndingAgain":0,"EndingWaiting":') for one in (well, late, off))
        self.assertEqual(run(there=Log(lines=[(1, well)])), ([], True))
        self.assertEqual(run(there=Log(lines=[(1, off)]), sites=({**SITE, "job": False},)), ([], True))
        self.assertIn("isn't known", run(there=Log(lines=[(1, off)]))[0][0][1])
        memory = told()
        said = run(there=Log(lines=[(1, late)]), now=DAILY + hours(2), memory=memory)[0]
        self.assertEqual(said[0][1].count("\n"), 2)  # that one fault, that it comes every day, and when it was sent
        self.assertIn("The directory's mails don't go out: one has been due for more than an hour.", said[0][1])
        self.assertEqual(run(there=Log(lines=[(1, late)]), now=DAILY + hours(3), memory=memory)[0], [])
        self.assertEqual(len(run(there=Log(lines=[(1, late)]), now=DAILY + hours(24), memory=memory)[0]), 1)

    def test_lines_that_came_in_together_count_in_their_own_order(self):
        line = lambda at, cases: {"timestamp": at, "ingestionTime": 5000, "message": json.dumps({"x": 9 - at, "ending": {**WELL, "EndingWaiting": cases}})}
        for events in ([line(1, 0), line(2, 2)], [line(2, 2), line(1, 0)], [line(1, 0), line(1, 2)]):  # the last two at the same moment: AWS's order
            logs = types.SimpleNamespace(get_log_events=lambda nextToken=None, **_: {"events": [] if nextToken else events, "nextBackwardToken": "a"})
            self.assertEqual(waiting.numbers(logs, "x", DAILY)["EndingWaiting"][1], 2)

    def test_a_day_that_comes_and_goes_is_told_once(self):
        memory, came = Memory(), []
        for hour in range(8):
            sent = run({**WELL, "EndingWaiting": 1, **({} if hour % 2 else {"EndingDecideDays": 3})}, now=DAILY + hours(hour) if hour < 7 else DAILY + hours(7), memory=memory)[0]
            came += [hour] if sent else []
        self.assertEqual(came, [0, 1])  # with the day, and once that it is gone

    def test_a_word_in_place_of_a_number_is_no_number(self):
        for wrong in ("2", True, [2], {"n": 2}):
            with self.subTest(wrong=wrong):
                sent, clean = run({**WELL, "EndingWaiting": wrong})
                self.assertTrue(clean)
                self.assertIn("How many cases wait for a person isn't known", sent[0][1])

    def test_nothing_of_the_line_but_the_known_numbers_is_told_or_logged(self):
        line = json.dumps({"at": 1, "g": "example-secret", "ending": {**WELL, "EndingWaiting": 2, "example-secret": 1, "household": "example-secret"}, "example-secret": 5})
        sent, _ = run(there=Log(lines=[(1, line)]))
        self.assertIn("2 cases wait", sent[0][1])
        self.assertNotIn("example-secret", sent[0][1] + run.log)

    def test_a_day_that_is_old_is_not_told(self):
        said = run({**WELL, "EndingWaiting": 1, "EndingDecideDays": (3, 50)})[0][0][1]
        self.assertIn("No last day is given for it", said)

    def test_what_else_calls_for_a_person(self):
        for name, value, words in (("EndingBroken", 1, "wasn't deleted in time"), ("MailsNoContact", 1, "Mails are being held back"), ("EndingUnreachedGone", 2, "nobody had decided"), ("EndingStopped", 1, "has stopped by itself"),
                                   ("EndingLate", 1, "due for deletion for more than a day"), ("MailsLate", 1, "mails don't go out"),
                                   ("LocksLacking", 1, "has lost most of them"), ("LocksWrong", 1, "in the two tables, or nobody has compared them"),
                                   ("EndingRunSeconds", 24 * 3600 + 1, "hasn't run to its end")):
            self.assertIn(words, run({**WELL, name: value})[0][0][1], name)
            self.assertIn(words, run({**WELL, name: value}, now=DAILY + hours(2), memory=told())[0][0][1], name)
        self.assertEqual(run({**WELL, "EndingRunSeconds": 24 * 3600})[0], [])

    def test_alarms_that_are_on_or_gone(self):
        self.assertIn("Still on: x-not-answering, x-unwell.", run(states={"x-not-answering": "ALARM", "x-unwell": "ALARM"})[0][0][1])
        self.assertEqual(run(states={"x-unwell": "ALARM"}, now=DAILY + hours(1), memory=told())[0], [], "its own message has just come")
        for state in ("INSUFFICIENT_DATA", "gone"):
            self.assertIn("Can't be told: x-unwell.", run(states={"x-unwell": state})[0][0][1])

    def test_what_cannot_be_read_is_said_and_is_no_clean_run(self):
        for how in ({"there": Log(fails=True)}, {"there": Log(fails=True), "now": DAILY + hours(3), "memory": told()}):
            sent, clean = run(**how)
            self.assertFalse(clean)
            self.assertIn("The directory's numbers can't be read, so whether a case waits for a person isn't known.", sent[0][1])
            self.assertNotIn("example-secret", sent[0][1] + run.log)
        sent, clean = run(here=Watch(fails=True))
        self.assertFalse(clean)
        self.assertIn("Which alarms are on can't be read.", sent[0][1])
        self.assertEqual(run(here=Watch(fails=True), now=DAILY + hours(1), memory=told()), ([], False))
        # one environment that can't be read doesn't hide the other
        sent, clean = run(here=Watch(fails=True), sites=(SITE, {**SITE, "name": "production"}))
        self.assertEqual([subject for subject, _ in sent], [f"Family {name}: something needs a person" for name in ("staging", "production")])

    def test_a_test_message_is_marked_and_says_what_is_there(self):
        ((subject, message),), _ = run(event={"test": True}, now=OTHER_HOUR)
        self.assertEqual(subject, "TEST: Family staging: nothing needs a person")
        self.assertIn("This is a test of the daily message.", message)
        self.assertIn("Nothing waits for a person.", message)
        memory = told(DAILY - hours(24))
        self.assertIn("2 cases wait", run({**WELL, "EndingWaiting": 2}, event={"test": True}, memory=memory)[0][0][1])
        self.assertEqual(memory.held, told(DAILY - hours(24)).held)  # the real one still comes
        for event in ({"test": "true"}, None, []):
            self.assertEqual(run(event=event)[0], [])

    def test_a_line_given_for_a_test_goes_the_whole_way_but_for_the_log(self):
        line = json.dumps({"at": 1, "g": 1, "ending": {**WELL, "EndingWaiting": 1, "EndingStopped": 1, "example-secret": 1}})
        memory, sites = told(), (SITE, {**SITE, "name": "production"})
        sent, clean = run(event={"test": True, "site": "staging", "line": line}, there=Log(fails=True), memory=memory, sites=sites, now=OTHER_HOUR)
        self.assertTrue(clean)
        ((subject, message),) = sent  # that environment alone
        self.assertEqual(subject, "TEST: Family staging: something needs a person")
        for words in ("This is a test of the daily message. What follows is made up.", "1 case waits for a person.", "has stopped by itself", "Sent at 03:05 UTC on 30 January.", 'Please answer when you see it: "It came, at 03:05 UTC."'):
            self.assertIn(words, message)
        self.assertNotIn("example-secret", message + run.log)
        self.assertNotIn("comes every day", message)
        self.assertEqual(memory.held, told().held)
        # and what comes if the directory stops writing: an empty one stands for no line at all
        ((_, message),), _ = run(event={"test": True, "site": "staging", "line": ""}, memory=told())
        self.assertIn(UNKNOWN, message)
        # never without the word "test", nor for an environment that isn't there
        self.assertEqual(run(event={"site": "staging", "line": line}, memory=told(), now=DAILY + hours(1))[0], [])
        for wrong in ({"line": line}, {"site": "example", "line": line}, {"site": "staging", "line": {"ending": {}}}):
            with self.assertRaises(ValueError):
                run(event={"test": True, **wrong})
        self.assertIn("Sent at 16:05 UTC on 30 January.", run({**WELL, "MailsLate": 1})[0][0][1])  # and a real one says when as well
        self.assertNotIn("Please answer", run({**WELL, "MailsLate": 1})[0][0][1])

    def test_everything_is_off_and_hangs_on_a_switch(self):
        self.assertEqual(re.findall(r"^\s+enabled\s+= (\w+)", IDENTITY, re.M), ["false", "false"])
        self.assertEqual(re.findall(r"^    (?:stage|prod)\s+= \{ line = (\w+), job = (\w+) \}", TF, re.M), [("false", "false")] * 2)
        for name, text in (("waiting", TF), ("identity", IDENTITY)):
            for block in re.findall(r'^resource "[^"]+" "[^"]+" \{\n.*?^\}', text, re.M | re.S):
                self.assertRegex(block, r"\n  (count|for_each)\s+= (local\.family_|\{ for pair in setproduct\(keys\(local\.family_outside_identity_on\))", name)

    def test_the_function_itself(self):
        did = []

        class Clients:
            def client(self, name, **keys):
                class One:
                    def assume_role(self, RoleArn, RoleSessionName, DurationSeconds):
                        did.append(("role", RoleArn))
                        return {"Credentials": {"AccessKeyId": "a", "SecretAccessKey": "b", "SessionToken": "c"}}
                    def publish(self, TopicArn, Subject, Message):
                        did.append(("sent", TopicArn, Subject))
                    def get_parameter(self, Name):
                        return {"Parameter": {"Value": "{}"}}
                    def put_parameter(self, Name, Type, Overwrite, Value):
                        did.append(("kept", Name, json.loads(Value)["staging"]["cases"]))
                if name not in ("cloudwatch", "logs"):
                    return One()
                return Log({**WELL, "EndingWaiting": 2}) if name == "logs" and keys == {"aws_access_key_id": "a", "aws_secret_access_key": "b", "aws_session_token": "c"} else Watch()

        with mock.patch.dict(sys.modules, boto3=Clients()), mock.patch.dict(os.environ, SITES=json.dumps([SITE]), DAILY_AT="16", TOPIC="topic", TOLD="/told"), contextlib.redirect_stdout(io.StringIO()):
            waiting.handler({})
        self.assertEqual(did, [("role", "example-role"), ("sent", "topic", "Family staging: something needs a person"), ("kept", "/told", 2)])

    def test_the_hour_and_the_role(self):
        self.assertIn('schedule_expression = "cron(5 * * * ? *)"', TF)
        self.assertIn('DAILY_AT = "16"', TF)
        self.assertEqual(re.findall(r'Action\s+= "(cloudwatch:\w+)"', TF), ["cloudwatch:DescribeAlarms"])
        self.assertEqual(re.findall(r'"?(logs:\w+)"', TF), ["logs:GetLogEvents", "logs:CreateLogStream", "logs:PutLogEvents"])
        module = "".join((ROOT / "modules/family-key-copies" / name).read_text() for name in ("policies.tf",))
        for named in ('prefix     = "${var.name}-key-copies"', 'log_group    = "/family/${local.prefix}"', f'log_stream   = "{waiting.STREAM}"'):  # what the role and the function name
            self.assertIn(named, module)
        self.assertIn('"/family/family-${env}-key-copies"', TF)

    @unittest.skipUnless(os.environ.get("FAMILY_TEST_TERRAFORM"), "an apply with made-up providers")
    def test_switched_on_with_made_up_providers(self):
        with tempfile.TemporaryDirectory(prefix="family-waiting-") as folder:
            root = Path(folder)
            (root / "scripts").mkdir()
            for name in ("family-outside.py", "family-waiting.py"):
                (root / "scripts" / name).write_text((ROOT / "scripts" / name).read_text())
            on = IDENTITY.replace("enabled          = false", "enabled          = true").replace("host             = null", 'host             = "example.invalid"')
            (root / "identity.tf").write_text(on)
            self.assertEqual(TF.count("{ line = false, job = false }"), 2)
            (root / "waiting.tf").write_text(TF.replace("{ line = false, job = false }", "{ line = true, job = true }"))
            (root / "around.tf").write_text(AROUND)
            (root / "account").mkdir()
            (root / "account" / "main.tf").write_text('output "account_id" {\n  value = "111122223333"\n}\n')
            (root / "on.tftest.hcl").write_text(CHECKS)
            env = {**os.environ, "CHECKPOINT_DISABLE": "1", "TF_IN_AUTOMATION": "1"}
            for command in (["init", "-backend=false", "-input=false", f"-plugin-dir={os.environ['FAMILY_TEST_PLUGINS']}"], ["test", "-no-color"]):
                done = subprocess.run([os.environ["FAMILY_TEST_TERRAFORM"], *command], cwd=root, env=env, capture_output=True, text=True, timeout=300)
                self.assertEqual(done.returncode, 0, done.stdout[-3000:] + done.stderr[-3000:])


# What the two files take from the rest of the repository.
AROUND = '''
terraform {
  required_providers {
    aws        = { source = "hashicorp/aws", configuration_aliases = [aws.family, aws.family_backup] }
    cloudflare = { source = "ejc3/cloudflare" }
    archive    = { source = "hashicorp/archive" }
  }
}
variable "aws_region" { default = "us-west-1" }
variable "cloudflare_account_id" { default = "example" }
variable "family_key_copies_stage_enabled" { default = true }
locals {
  family_identity_stage_hostname = "stage.example.invalid"
  family_outside_networks        = toset(["IPv4", "IPv6"])
  family_outside_asks            = jsonencode([])
}
data "aws_caller_identity" "current" {}
resource "aws_sns_topic" "cost_alerts" { name = "cost-alerts" }
resource "aws_iam_role" "family_outside" {
  name               = "family-outside"
  assume_role_policy = "{}"
}
module "family_account" { source = "./account" }
module "family_backup_account" { source = "./account" }
output "asks" {
  value     = local.family_outside_asks_here
  sensitive = true
}
'''
CHECKS = '''
mock_provider "aws" {
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-west-1:444455556666:example" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::444455556666:role/example" }
  }
  mock_resource "aws_ssm_parameter" {
    defaults = { arn = "arn:aws:ssm:us-west-1:444455556666:parameter/example" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-west-1:444455556666:log-group:example" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-west-1:444455556666:function:example" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-west-1:444455556666:rule/example" }
  }
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "444455556666" }
  }
}
mock_provider "aws" { alias = "family" }
mock_provider "aws" { alias = "family_backup" }
mock_provider "cloudflare" {
  mock_resource "cloudflare_zero_trust_access_service_token" {
    defaults = { expires_at = "2099-01-01T00:00:00Z", client_id = "example-id", client_secret = "example-secret" }
  }
}
run "on" {
  command = apply
  assert {
    condition     = length(aws_cloudwatch_metric_alarm.family_outside_identity) + length(aws_cloudwatch_metric_alarm.family_outside_identity_words) + length(aws_cloudwatch_metric_alarm.family_outside_identity_certificate) == 8
    error_message = "four alarms for each environment, as the cost says"
  }
  assert {
    condition     = [for one in aws_cloudwatch_metric_alarm.family_outside_identity["stage"].metric_query : one.expression if one.return_data == true] == ["ipv4 + ipv6"] && toset([for one in aws_cloudwatch_metric_alarm.family_outside_identity["prod"].metric_query : one.metric[0].dimensions.Site if one.return_data != true]) == toset(["identity-production"])
    error_message = "one message over both networks, of that environment alone"
  }
  assert {
    condition     = length(cloudflare_zero_trust_access_service_token.family_outside_identity) == 1 && length(aws_ssm_parameter.family_outside_identity) == 1
    error_message = "only staging is behind Access"
  }
  assert {
    condition     = [for ask in jsondecode(nonsensitive(output.asks)) : lookup(ask, "access", "none")] == ["none", "/family-outside/identity-stage-access"] && !strcontains(nonsensitive(output.asks), "ecret")
    error_message = "the settings name the token's place and don't hold it"
  }
  assert {
    condition     = [for site in jsondecode(aws_lambda_function.family_waiting[0].environment[0].variables.SITES) : length(site.alarms)] == [4, 4]
    error_message = "every alarm that calls for a person is looked at"
  }
  assert {
    condition     = jsondecode(aws_iam_role.family_waiting_numbers_stage[0].assume_role_policy).Statement[0].Condition.ArnEquals["aws:PrincipalArn"] == "arn:aws:iam::444455556666:role/family-waiting" && [for one in jsondecode(aws_iam_role_policy.family_waiting_numbers_prod[0].policy).Statement : [one.Action, one.Resource]] == [["logs:GetLogEvents", "arn:aws:logs:us-west-1:111122223333:log-group:/family/family-prod-key-copies:log-stream:directory"]]
    error_message = "one function may take it, and it reads the one log"
  }
  assert {
    condition     = length(aws_iam_role.family_waiting_numbers_stage) == 1 && length(aws_iam_role.family_waiting_numbers_prod) == 1
    error_message = "one role in each account"
  }
  assert {
    condition     = [for one in jsondecode(aws_iam_role_policy.family_waiting[0].policy).Statement : one.Resource if one.Action == "sts:AssumeRole"] == ["arn:aws:iam::111122223333:role/family-waiting-numbers", "arn:aws:iam::111122223333:role/family-waiting-numbers"]
    error_message = "it may take those two roles and no other"
  }
}
'''

if __name__ == "__main__":
    unittest.main(buffer=True)
