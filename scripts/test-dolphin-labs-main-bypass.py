#!/usr/bin/env python3
"""scripts/dolphin-labs-main-bypass.py against a made-up GitHub with a clock of its own. Offline."""
import contextlib
import copy
import datetime
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "dolphin-labs-main-bypass.py"
QUEUE = {"actor_id": 5944557, "actor_type": "Integration", "bypass_mode": "pull_request"}
OTHER = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
CHECKS = ["dolphin / unit", "review decision", "head review", "preflight / checks"]
RULESET = {
    "id": 7,
    "name": "main-pr-required",
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
    "rules": [
        {"type": "deletion"},
        {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": c} for c in CHECKS]}},
    ],
    "updated_at": "2026-12-21T05:25:04Z",
    "bypass_actors": [QUEUE],
}
START = datetime.datetime(2026, 12, 29, 7, 30, tzinfo=datetime.timezone.utc).timestamp()
MINUTE = 60


def stamp(at):
    return datetime.datetime.fromtimestamp(at, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load():
    spec = importlib.util.spec_from_file_location("bypass", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def batch(number, green=0, landed=None, checks=None, head="merge-queue/batch-1", by="dolphin-labs-merge-queue"):
    """A batch's pull request as GitHub answers the script's question; times in minutes after START. `checks`: what is
    not simply green, by alias, as a list of (id, conclusion, minute)."""
    def runs(alias):
        said = (checks or {}).get(alias, [(1, "SUCCESS", green)])
        return {alias: {"nodes": [{"databaseId": i, "conclusion": c, "completedAt": stamp(START + m * MINUTE) if c else None} for i, c, m in said]}}
    review = (checks or {}).get("review", ("SUCCESS", green))
    return {
        "number": number, "state": "OPEN" if landed is None else "MERGED", "headRefName": head, "author": {"login": by},
        "mergedAt": None if landed is None else stamp(START + landed * MINUTE),
        "commits": {"nodes": [{"commit": {
            "status": review and {"context": {"state": review[0], "createdAt": stamp(START + review[1] * MINUTE)}},
            "controller": {"nodes": [{**runs("unit"), **runs("decision")}]},
            "actions": {"nodes": [runs("preflight")]},
        }}]},
    }


class World:
    """GitHub, its clock and the issue. `pulls(minute)` is what there is of batches then."""

    def __init__(self, module):
        self.now = START
        self.ruleset = copy.deepcopy(RULESET)
        self.pulls = lambda minute: []
        self.alerts = lambda minute: []
        self.comments = []
        self.sent = []
        self.before = lambda method, path: None
        self.points = 5000
        self.errors = lambda minute: None
        self.branches = lambda minute: False
        self.rulesets = [{"id": 28, "name": "merge-queue-batches"}, {"id": 7, "name": "main-pr-required"}]
        self.me = "OWNER"
        module.gh = self.gh
        module.time = self
        self.module = module

    # The clock.
    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def minute(self):
        return (self.now - START) / MINUTE

    def bypass(self):
        return QUEUE in self.ruleset["bypass_actors"]

    def comment(self, body, by="OWNER", at=None):
        when = stamp(self.now if at is None else START + at * MINUTE)
        self.comments.append({"id": len(self.comments) + 1, "body": body, "author_association": by, "created_at": when, "updated_at": when})
        return self.comments[-1]

    def gh(self, *args, body=None):
        body = copy.deepcopy(body)
        method = args[1] if args[0] == "-X" else "GET"
        path = args[2] if args[0] == "-X" else args[0]
        self.before(method, path)
        if path == "graphql":
            pulls = self.pulls(self.minute())
            opened = [one for one in pulls if one["state"] == "OPEN"]
            if self.errors(self.minute()):
                return {"data": {"repository": None}, "errors": [{"message": "timeout"}]}
            return {"data": {"repository": {
                "refs": {"pageInfo": {"hasNextPage": self.branches(self.minute())}, "nodes": [{"associatedPullRequests": {"nodes": [one]}} for one in opened] + [{"associatedPullRequests": {"nodes": []}}]},
                "pullRequests": {"nodes": [one for one in pulls if one["state"] == "MERGED"]},
                "issues": {"nodes": [{"title": title} for title in self.alerts(self.minute())]},
            }}}
        if path.startswith("repos/ejc3/aws/issues"):
            if method == "POST":
                return dict(self.comment(body["body"], by=self.me))
            if method == "PATCH":
                one = self.comments[int(path.rsplit("/", 1)[1]) - 1]
                one.update(body=body["body"], updated_at=stamp(self.now))
                return dict(one)
            if "since=" in path:
                since = path.split("since=")[1].split("&")[0]
                return copy.deepcopy([one for one in self.comments if one["updated_at"] >= since])
            page = int(path.split("&page=")[1])
            return copy.deepcopy(self.comments[(page - 1) * 100:page * 100])
        if path == "rate_limit":
            return {"resources": {"graphql": {"remaining": self.points}}}
        if method == "PUT":
            assert path == "repos/dolphin-labs-hq/dolphin-labs/rulesets/7", path
            self.sent.append((self.minute(), body))
            self.ruleset.update(body)
            return copy.deepcopy(self.ruleset)
        if "/rulesets?" in path:
            # GitHub's own default is 30 a page and the organization's with them.
            assert path.endswith("/rulesets?includes_parents=false&per_page=100"), path
            return [{**one, "name": self.ruleset["name"]} if one["id"] == 7 else one for one in self.rulesets]
        assert path == "repos/dolphin-labs-hq/dolphin-labs/rulesets/7", path
        return copy.deepcopy(self.ruleset)


class Case(unittest.TestCase):
    def setUp(self):
        self.module = load()
        self.world = World(self.module)
        for each in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.addCleanup(signal.signal, each, signal.getsignal(each))

    def run_it(self, *args):
        """(what it exits with, what it said)."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), unittest.mock.patch.object(sys, "argv", ["x", *args]):
            try:
                code = self.module.main()
            except self.module.Refused as problem:
                code = "unsettled" if isinstance(problem, self.module.Unsettled) else "refused"
                print(problem)
            except SystemExit as ended:
                code = ended.code
        return code, out.getvalue()

    def trial(self, *more):
        return self.run_it("off", "--apply", "--for", "60m", "--issue", "9", *more)


class TheRuleset(Case):
    def test_without_apply_nothing_is_written(self):
        for what in ("off", "on"):
            self.world.ruleset["bypass_actors"] = [QUEUE] if what == "off" else []
            code, said = self.run_it(what)
            self.assertEqual(code, 0, said)
            self.assertIn("nothing written", said)
        self.assertEqual(self.world.sent, [])

    def test_on_sends_the_list_alone_and_a_second_time_nothing(self):
        self.world.ruleset["bypass_actors"] = []
        code, said = self.run_it("on", "--apply")
        self.assertEqual((code, self.world.sent), (0, [(0, {"bypass_actors": [QUEUE]})]), said)
        self.assertIn("everything else as it was", said)
        self.assertIn("nothing to do", self.run_it("on", "--apply")[1])
        self.assertEqual(len(self.world.sent), 1)

    def test_on_works_when_something_is_wrong_already(self):
        def no_checks(ruleset):
            ruleset["rules"].pop()
        for wrong in (lambda r: r.update(enforcement="disabled"), no_checks, lambda r: r.update(conditions={"ref_name": {"include": []}})):
            self.world.ruleset = {**copy.deepcopy(RULESET), "bypass_actors": [OTHER]}
            wrong(self.world.ruleset)
            code, said = self.run_it("on", "--apply")
            self.assertEqual(code, 0, said)
            self.assertEqual(self.world.ruleset["bypass_actors"], [OTHER, QUEUE])

    def test_off_is_refused_when_it_would_hold_the_queue_to_less_than_meant(self):
        cases = [(lambda r: r["bypass_actors"].append(OTHER), "others may bypass"),
                 (lambda r: r.update(enforcement="evaluate"), "not active"),
                 (lambda r: r.update(conditions={"ref_name": {"include": ["refs/heads/x"]}}), "default branch"),
                 (lambda r: r.update(target="tag"), "default branch"),
                 (lambda r: r.update(name="renamed"), "found 0"),
                 (lambda r: r.pop("bypass_actors"), "does not administer")]
        cases += [(lambda r, i=i: r["rules"][1]["parameters"]["required_status_checks"].pop(i), name) for i, name in enumerate(CHECKS)]
        for wrong, why in cases:
            self.world.ruleset = copy.deepcopy(RULESET)
            wrong(self.world.ruleset)
            for args in (("off",), ("off", "--apply", "--for", "60m", "--issue", "9")):
                code, said = self.run_it(*args)
                self.assertEqual(code, "refused", said)
                self.assertIn(why, said)
        self.assertEqual((self.world.sent, self.world.comments), ([], []))

    def test_two_rulesets_of_that_name_are_one_too_many(self):
        self.world.rulesets.append({"id": 8, "name": "main-pr-required"})
        for what in ("on", "off"):
            code, said = self.run_it(what)
            self.assertEqual((code, "found 2" in said), ("refused", True), said)

    def test_the_queue_listed_in_another_mode_is_still_the_queue(self):
        self.world.ruleset["bypass_actors"] = [{**QUEUE, "bypass_mode": "always"}, OTHER]
        self.assertEqual(self.run_it("on", "--apply")[0], 0)
        self.assertEqual(self.world.ruleset["bypass_actors"], [OTHER, QUEUE])

    def test_the_queue_that_may_always_go_past_the_rules_is_not_off(self):
        self.world.ruleset["bypass_actors"] = [{**QUEUE, "bypass_mode": "always"}]
        self.assertIn("-> []; nothing written", self.run_it("off")[1])
        self.world.pulls = lambda minute: [batch(n, green=n, landed=n) for n in (1, 2, 3)]
        self.assertEqual(self.trial()[0], 0)
        self.assertEqual(self.world.sent, [(0, {"bypass_actors": []})])

        def always(minute):
            self.world.ruleset["bypass_actors"] = [{**QUEUE, "bypass_mode": "always"}]
            return []
        self.setUp()
        self.world.pulls = always
        self.assertEqual(self.trial()[0], 3)
        self.assertEqual(self.world.ruleset["bypass_actors"], [QUEUE])

    def test_a_key_that_github_adds_to_an_actor_makes_nobody_a_stranger(self):
        self.world.ruleset["bypass_actors"] = [{**QUEUE, "new": 1}]
        self.assertIn("nothing written", self.run_it("off")[1])
        self.assertIn("nothing to do", self.run_it("on")[1])

    def test_a_change_that_was_sent_and_not_confirmed_is_never_called_refused_alone(self):
        self.world.ruleset["bypass_actors"] = []
        put = []

        def away(method, path):
            if method == "PUT":
                put.append(1)
            elif put:
                raise self.module.Refused("HTTP 502")
        self.world.before = away
        code, said = self.run_it("on", "--apply")
        self.assertEqual(code, "unsettled")
        self.assertIn("THE CHANGE WAS SENT", said)

    def test_a_change_that_github_took_and_did_not_make_is_said(self):
        self.world.ruleset["bypass_actors"] = []
        real = self.module.gh
        self.module.gh = lambda *args, body=None: {} if "PUT" in args else real(*args, body=body)
        code, said = self.run_it("on", "--apply")
        self.assertEqual(code, "unsettled")
        self.assertIn("GitHub still answers", said)

    def test_what_somebody_else_changed_meanwhile_is_said_and_not_undone(self):
        self.world.ruleset["bypass_actors"] = []

        def meanwhile(method, path):
            if method == "PUT":
                self.world.ruleset["rules"].append({"type": "required_linear_history"})
        self.world.before = meanwhile
        self.assertIn("something else changed in rules", self.run_it("on", "--apply")[1])
        self.assertEqual(len(self.world.ruleset["rules"]), 3)

    def test_off_is_only_on_trial(self):
        for args in ((), ("--for", "60m"), ("--issue", "9"), ("--for", "60", "--issue", "9"), ("--for", "5m", "--issue", "9"), ("--for", "241m", "--issue", "9")):
            self.assertEqual(self.run_it("off", "--apply", *args)[0], 2, args)
        self.assertEqual(self.world.sent, [])


class TheTrial(Case):
    def back(self, why, at=None):
        code, said = self.trial()
        self.assertEqual(code, 3, said)
        self.assertTrue(self.world.bypass(), said)
        self.assertEqual([one["bypass_actors"] for _, one in self.world.sent], [[], [QUEUE]])
        self.assertIn(why, said)
        note = next(one["body"] for one in self.world.comments if one["body"].startswith("<!--"))
        self.assertIn("dolphin-labs-main-bypass: back", note)
        self.assertIn(why, note)
        if at is not None:
            self.assertLessEqual(abs(self.world.sent[1][0] - at), 1.01, said)

    def test_three_batches_landed_green_and_it_stays_off(self):
        self.world.pulls = lambda minute: [batch(n, green=n, landed=n + 1) for n in (5, 20, 40) if n + 1 <= minute]
        code, said = self.trial()
        self.assertEqual(code, 0, said)
        self.assertFalse(self.world.bypass())
        self.assertEqual(self.world.sent, [(0, {"bypass_actors": []})])
        self.assertGreaterEqual(self.world.minute(), 60)
        self.assertIn("dolphin-labs-main-bypass: kept", self.world.comments[-1]["body"])
        self.assertIn("dolphin-labs-hq/dolphin-labs#40", self.world.comments[-1]["body"])

    def test_a_batch_that_landed_is_counted_when_github_no_longer_lists_it(self):
        self.world.pulls = lambda minute: [batch(n, green=n, landed=n + 1) for n in (5, 20, 40) if n + 1 <= minute < n + 4]
        self.assertEqual(self.trial()[0], 0)

    def test_two_are_not_enough(self):
        self.world.pulls = lambda minute: [batch(n, green=n, landed=n + 1) for n in (5, 20) if n + 1 <= minute]
        self.back("2 batches landed", at=60)

    def test_what_landed_before_or_not_green_or_is_no_batch_does_not_count(self):
        self.world.pulls = lambda minute: [
            batch(1, green=-9, landed=-5), batch(2, landed=1, checks={"unit": [(1, "FAILURE", 0)]}), batch(3, landed=1, head="fix"),
            {**batch(4, landed=1, by="somebody"), "commits": {"nodes": []}}, batch(5, landed=1, checks={"review": None}), batch(6, landed=1, checks={"decision": []}),
            batch(7, landed=1), batch(8, landed=2)]
        self.back("2 batches landed", at=60)

    def test_a_green_batch_that_does_not_land_for_ten_minutes_brings_it_back_at_once(self):
        self.world.pulls = lambda minute: [batch(7, green=12)] if minute >= 12 else []
        self.back("#7 has had its four checks green for over 10 minutes", at=23)

    def test_the_tries_to_land_do_not_start_the_ten_minutes_again(self):
        # Each marks the batch ready, and a preflight that skips itself is listed, or still going.
        tried = lambda minute: [(1, "SUCCESS", 5)] + [(n, "SKIPPED" if n < minute else None, n) for n in range(6, int(minute) + 1)]
        self.world.pulls = lambda minute: [batch(7, green=5, checks={"preflight": tried(minute)})] if minute >= 5 else []
        self.back("#7 has had its four checks green", at=16)

    def test_nor_does_a_check_that_is_judged_anew_and_dated_so(self):
        for alias in ("review", "unit", "decision"):
            self.setUp()

            def pulls(minute):
                anew = int(minute)
                return [batch(7, green=5, checks={alias: ("SUCCESS", anew) if alias == "review" else [(anew, "SUCCESS", anew)]})] if minute >= 5 else []
            self.world.pulls = pulls
            self.back("#7 has had its four checks green", at=16)

    def test_but_a_look_that_saw_it_not_green_does(self):
        three = [batch(n, green=n, landed=n) for n in (1, 2, 3)]
        self.world.pulls = lambda minute: three + ([] if minute > 26 else [batch(7, green=5 if minute < 14 else 18, checks={"unit": [(1, "FAILURE", 14)]} if 14 <= minute < 18 else None)])
        self.assertEqual(self.trial()[0], 0)

    def test_what_a_batch_waited_before_the_change_is_not_held_against_it(self):
        self.world.pulls = lambda minute: [batch(7, green=-30)]
        self.back("#7 has had its four checks green", at=11)

    def test_a_batch_that_is_red_or_open_in_one_check_waits_rightly(self):
        for alias, run in (("review", ("PENDING", 0)), ("unit", [(1, "SUCCESS", 0), (2, None, 0)]), ("decision", [(1, "FAILURE", 0)]), ("preflight", [(1, "SUCCESS", 0), (2, "FAILURE", 0)])):
            self.setUp()
            self.world.pulls = lambda minute, c={alias: run}: [batch(7, checks=c)] + [batch(n, green=n, landed=n) for n in (1, 2, 3) if n <= minute]
            self.assertEqual(self.trial()[0], 0, alias)

    def test_at_the_end_a_batch_on_its_way_in_is_waited_for(self):
        three = [batch(n, green=n, landed=n) for n in (1, 2, 3)]
        self.world.pulls = lambda minute: three + [batch(7, green=57)]
        self.back("#7 has had its four checks green", at=68)

    def test_and_one_that_turned_green_after_the_end_is_not(self):
        three = [batch(n, green=n, landed=n) for n in (1, 2, 3)]
        self.world.pulls = lambda minute: three + ([batch(7, green=55)] if 55 <= minute < 62 else []) + ([batch(8, green=61)] if minute >= 61 else [])
        self.assertEqual(self.trial()[0], 0)
        self.assertLess(self.world.minute(), 64)

    def test_the_controllers_alarms_bring_it_back(self):
        for alarm in ("dolphin-ci-controller-down", "dolphin-ci-controller-silent"):
            self.setUp()
            self.world.alerts = lambda minute: ["dolphin-ci-controller-behind"] + ([alarm] if minute >= 7 else [])
            self.back(f"{alarm} has an open issue", at=7)

    def test_landings_prove_nothing_once_somebody_has_put_it_back(self):
        def pulls(minute):
            if minute >= 30:
                self.world.ruleset["bypass_actors"] = [QUEUE]
            return [batch(n, green=n, landed=n) for n in (1, 2, 3)]
        self.world.pulls = pulls
        code, said = self.trial()
        self.assertEqual((code, len(self.world.sent)), (3, 1), said)
        self.assertIn("put back by somebody", self.world.comments[-1]["body"])
        self.assertIn("dolphin-labs-main-bypass: back", self.world.comments[-1]["body"])

    def test_it_does_not_begin_with_too_few_points_to_watch_with(self):
        self.world.points = 2159
        code, said = self.trial()
        self.assertEqual((code, self.world.sent, self.world.comments), ("refused", [], []), said)
        self.world.points = 2160
        self.assertEqual(self.trial()[0], 3)

    def test_an_answer_with_errors_or_too_many_branches_is_a_look_that_failed(self):
        for what in ("errors", "branches"):
            self.setUp()
            self.world.pulls = lambda minute: [batch(n, green=n, landed=n) for n in (1, 2, 3)]
            setattr(self.world, what, lambda minute: minute >= 20)
            self.back("could not be read for 10 minutes", at=30)

    def test_the_end_is_not_decided_on_a_look_that_failed(self):
        self.world.pulls = lambda minute: [batch(n, green=n, landed=n) for n in (1, 2, 3)] + ([batch(7, green=58)] if minute >= 63 else [])
        self.world.errors = lambda minute: 58 <= minute < 63
        self.back("#7 has had its four checks green", at=69)

    def test_the_owners_word_brings_it_back_and_nobody_elses(self):
        self.world.comment("put it back", at=-20)
        self.world.sleep_was = self.world.sleep

        def sleep(seconds):
            self.world.sleep_was(seconds)
            if self.world.minute() == 5:
                self.world.comment("Put it back!", by="NONE")
                self.world.comment("should we put it back?")
            if self.world.minute() == 9:
                self.world.comment("Put it back.")
        self.world.sleep = sleep
        self.back("a comment here asked for it at 07:39 UTC", at=9)

    def test_ten_minutes_without_a_look_bring_it_back_and_less_does_not(self):
        three = [batch(n, green=n, landed=n) for n in (1, 2, 3)]

        def world(until):
            self.setUp()
            self.world.pulls = lambda minute: three

            def away(method, path):
                if path == "graphql" and 20 <= self.world.minute() < until:
                    raise self.module.Refused("HTTP 502")
            self.world.before = away
        world(29)
        self.assertEqual(self.trial()[0], 0)
        world(99)
        self.back("could not be read for 10 minutes", at=30)

    def test_an_answer_of_another_form_is_a_look_that_failed(self):
        self.world.pulls = lambda minute: [{"number": 1, "state": "OPEN"}]
        self.back("could not be read for 10 minutes", at=11)

    def test_a_head_review_that_came_last_is_the_moment_it_turned_green(self):
        self.world.pulls = lambda minute: [batch(7, green=2, checks={"review": ("SUCCESS", 20)})] if minute >= 20 else []
        self.back("#7 has had its four checks green", at=31)

    def test_putting_it_back_survives_what_nobody_thought_of(self):
        tries = []

        def odd(method, path):
            if method == "PUT" and self.world.sent:
                tries.append(1)
                if len(tries) < 4:
                    raise [KeyError("x"), OSError("no gh"), TypeError("y")][len(tries) - 1]
        self.world.before = odd
        self.back("0 batches landed")
        self.assertEqual(len(tries), 4)

    def test_nobody_reading_its_output_stops_nothing(self):
        class Closed(io.StringIO):
            def write(self, text):
                raise BrokenPipeError
        with contextlib.redirect_stdout(Closed()), contextlib.redirect_stderr(Closed()):
            self.assertFalse(self.module.trial(60, 9))
        self.assertTrue(self.world.bypass())

    def test_putting_it_back_goes_on_until_it_is_back(self):
        tries = []

        def away(method, path):
            if method == "PUT" and self.world.sent:
                tries.append(self.world.minute())
                if len(tries) < 8:
                    raise self.module.Refused("HTTP 502")
        self.world.before = away
        self.back("0 batches landed", at=64)
        self.assertEqual(len(tries), 8)

    def test_when_it_cannot_be_put_back_it_says_so_and_leaves_the_note_running(self):
        def away(method, path):
            if method == "PUT" and self.world.sent:
                raise self.module.Refused("HTTP 403")
        self.world.before = away
        code, said = self.trial()
        self.assertEqual(code, "unsettled")
        self.assertIn("do it by hand", said)
        self.assertIn("dolphin-labs-main-bypass: running", self.world.comments[-1]["body"])

    def test_a_signal_brings_it_back_and_a_second_one_does_not_stop_that(self):
        self.world.sleep_was = self.world.sleep

        def sleep(seconds):
            self.world.sleep_was(seconds)
            if self.world.minute() >= 4:
                os.kill(os.getpid(), signal.SIGTERM)

        def again(method, path):
            if method == "PUT" and self.world.sent:
                os.kill(os.getpid(), signal.SIGHUP)
        self.world.sleep, self.world.before = sleep, again
        self.back("Ended SIGTERM", at=4)

    def test_a_signal_at_the_very_end_of_the_trial_brings_it_back_too(self):
        real, ended = signal.signal, []

        def in_the_last_lines(number, handler):
            if handler is signal.SIG_IGN and not ended:
                ended.append(1)
                os.kill(os.getpid(), signal.SIGINT)
            return real(number, handler)
        with unittest.mock.patch.object(signal, "signal", in_the_last_lines), self.assertRaises(self.module.Ended), contextlib.redirect_stdout(io.StringIO()):
            self.module.trial(60, 9)
        self.assertTrue(self.world.bypass())

    def test_nothing_is_taken_off_without_a_note_that_settle_can_go_by(self):
        def away(method, path):
            if method == "POST":
                raise self.module.Refused("HTTP 403")
        self.world.before = away
        code, said = self.trial()
        self.assertEqual((code, self.world.sent), ("refused", []), said)
        self.assertIn("nothing was changed", said)
        self.setUp()
        self.world.me = "NONE"
        self.assertEqual(self.trial()[0], 3)
        self.assertEqual(self.world.sent, [])

    def test_the_note_of_a_good_trial_is_written_until_it_is_there(self):
        self.world.pulls = lambda minute: [batch(n, green=n, landed=n) for n in (1, 2, 3)]

        def away(method, path):
            if method == "PATCH" and self.world.minute() < until:
                raise self.module.Refused("HTTP 502")
        self.world.before, until = away, 65
        self.assertEqual(self.trial()[0], 0)
        self.assertIn("dolphin-labs-main-bypass: kept", self.world.comments[-1]["body"])
        self.setUp()
        self.world.pulls = lambda minute: [batch(n, green=n, landed=n) for n in (1, 2, 3)]
        self.world.before, until = away, 999
        code, said = self.trial()
        self.assertEqual(code, "unsettled")
        self.assertIn("`settle` will put the bypass back", said)

    def test_a_second_trial_beside_the_first_is_refused(self):
        self.world.ruleset["bypass_actors"] = []
        self.assertIn("is off already", self.trial()[1])
        self.world.ruleset["bypass_actors"] = [QUEUE]
        self.world.comment("<!-- dolphin-labs-main-bypass: running -->\nx")
        self.assertIn("`settle` first", self.trial()[1])
        self.assertEqual(self.world.sent, [])


class ADeadTrial(Case):
    def died(self, minute):
        """A trial whose process is gone at that minute, with nothing run after it."""
        class Gone(BaseException):
            pass
        sleep = self.world.sleep

        def until(seconds):
            sleep(seconds)
            if self.world.minute() >= minute:
                raise Gone
        self.world.sleep = until
        put_back, self.module.put_back = self.module.put_back, lambda: (_ for _ in ()).throw(Gone())
        with self.assertRaises(Gone), contextlib.redirect_stdout(io.StringIO()):
            self.module.trial(60, 9)
        self.world.sleep, self.module.put_back = sleep, put_back
        self.assertFalse(self.world.bypass())

    def test_settle_leaves_a_living_one_alone_and_puts_a_dead_one_back(self):
        self.died(12)
        for minute, back in ((13, False), (24, False), (26, True)):
            self.world.now = START + minute * MINUTE
            code, said = self.run_it("settle", "--issue", "9")
            self.assertEqual((code, self.world.bypass()), (0, back), said)
        self.assertIn("counts as dead", self.world.comments[-1]["body"])
        self.assertIn("no trial is running (the last one: back), the bypass is on", self.run_it("settle", "--issue", "9")[1])

    def test_one_that_died_right_after_the_change_is_noticed_too(self):
        self.died(1)
        self.world.now = START + 17 * MINUTE
        self.run_it("settle", "--issue", "9")
        self.assertTrue(self.world.bypass())

    def test_settle_keeps_off_what_proved_good_and_does_nothing_without_a_trial(self):
        self.world.pulls = lambda minute: [batch(n, green=n, landed=n) for n in (1, 2, 3)]
        self.assertIn("none yet", self.run_it("settle", "--issue", "9")[1])
        self.trial()
        self.world.now += 999 * MINUTE
        self.assertIn("the last one: kept", self.run_it("settle", "--issue", "9")[1])
        self.assertFalse(self.world.bypass())

    def test_a_strangers_note_is_not_read(self):
        self.world.comment("<!-- dolphin-labs-main-bypass: running -->", by="NONE", at=-99)
        self.assertIn("none yet", self.run_it("settle", "--issue", "9")[1])

    def test_off_without_a_trial_that_proved_it_is_put_back_whatever_the_note_says(self):
        for note in (None, "<!-- dolphin-labs-main-bypass: back -->"):
            self.setUp()
            self.world.ruleset["bypass_actors"] = []
            if note:
                self.world.comment(note, at=-99)
            self.assertEqual(self.run_it("settle", "--issue", "9")[0], 0)
            self.assertTrue(self.world.bypass())
            self.assertIn("no trial here had shown", self.world.comments[-1]["body"])

    def test_the_note_is_found_behind_a_hundred_other_comments(self):
        for _ in range(150):
            self.world.comment("words", at=-99)
        self.world.comment("<!-- dolphin-labs-main-bypass: kept -->", at=-98)
        self.world.ruleset["bypass_actors"] = []
        self.assertIn("the last one: kept", self.run_it("settle", "--issue", "9")[1])

    def test_an_account_that_may_not_is_told_within_two_minutes(self):
        self.world.ruleset["bypass_actors"] = []

        def away(method, path):
            if method == "PUT":
                raise self.module.Refused("HTTP 403")
        self.world.before = away
        self.assertEqual(self.run_it("settle", "--issue", "9")[0], "unsettled")
        self.assertLessEqual(self.world.minute(), 2)

    def test_settle_needs_its_issue(self):
        self.assertEqual(self.run_it("settle")[0], 2)


class AsACommand(unittest.TestCase):
    def test_gh_gets_the_list_alone_on_its_input_and_its_error_is_said(self):
        with tempfile.TemporaryDirectory() as folder:
            here = Path(folder)
            (here / "live").write_text(json.dumps({**RULESET, "bypass_actors": []}))
            (here / "gh").write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
live = Path({str(here / "live")!r})
args = sys.argv[1:]
if "PUT" in args:
    assert args == ["api", "-X", "PUT", "repos/dolphin-labs-hq/dolphin-labs/rulesets/7", "--input", "-"], args
    live.write_text(json.dumps({{**json.loads(live.read_text()), **json.load(sys.stdin)}}))
if "rulesets?" in args[-1]:
    print('[{{"id": 7, "name": "main-pr-required"}}]')
elif live.exists():
    print(live.read_text())
else:
    sys.exit("gh: Not Found (HTTP 404)")
""")
            (here / "gh").chmod(0o755)
            env = {**os.environ, "PATH": f"{here}:{os.environ['PATH']}"}
            run = lambda: subprocess.run([sys.executable, "-B", str(SCRIPT), "on", "--apply"], env=env, text=True, capture_output=True)
            done = run()
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads((here / "live").read_text())["bypass_actors"], [QUEUE])
            # A call that hangs is one that failed, and so is an answer that is none.
            (here / "gh").rename(here / "real")
            for body, why in (("sleep 9", "TimeoutExpired"), ("echo '<html>'", "JSONDecodeError")):
                (here / "gh").write_text(f"#!/bin/sh\n{body}\n")
                (here / "gh").chmod(0o755)
                with unittest.mock.patch.dict(os.environ, env):
                    module = load()
                    module.LIMIT = 0.2
                    with self.assertRaisesRegex(module.Refused, why):
                        module.gh("x")
            (here / "real").replace(here / "gh")
            (here / "live").unlink()
            done = run()
            self.assertEqual(done.returncode, 1)
            self.assertRegex(done.stderr, "^refused: .*HTTP 404")


if __name__ == "__main__":
    unittest.main(buffer=True)
