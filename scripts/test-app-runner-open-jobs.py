#!/usr/bin/env python3
"""App runners: the list of open jobs (runner-app/app_runner.py, "open jobs"), replayed through four stretches of 2026-12-22.

The simulator is scripts/test-app-runner-replay.py: the real controller among simulated GitHub, EC2, DynamoDB and Lambda. The jobs are
that day's, with GitHub's times: `stolen` (13:20 to 14:50; from 13:57 other jobs took the machines of three that waited 17
minutes), `burst` (10:50 to 11:50, 43 jobs within 85 s), `quiet` (06:50 to 08:20) and `evening` (16:15 to 16:47: at 16:30 the full
pool refused 41 jobs, and 28 of them were not tried again by 16:44, with places free; the 28 jobs that had not ended when it was
recorded have their size's median length). Each runs at three speeds of GitHub.
Nothing here touches AWS or GitHub.
"""
import importlib.util
import json
import random
import statistics
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("app_runner_replay", ROOT / "scripts" / "test-app-runner-replay.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

# The tick on the same cases (main at 4518f55, 2026-12-22), over six runs that start 0 to 50 s into a minute (80 for the first
# case): (jobs that waited over 5 minutes, the most in one run; mean wait; the shortest of the longest waits; GitHub calls).
# None: some jobs had not started when it ended. In the first case the pool is full for so long that the best order there is
# leaves 24 jobs over 5 minutes; over 80 runs the tick left 25 to 33 (29.2 on average) and the list 24 to 32 (28.3).
TICK = {("stolen", 0.5): (33, 115, 712, 4331), ("stolen", 1.2): (41, 177, 1205, 3002), ("stolen", 2.5): (74, 746, None, 2087),
        ("burst", 0.5): (29, 72, 373, 3292), ("burst", 1.2): (64, 117, 630, 2309), ("burst", 2.5): (92, 664, None, 1654),
        ("quiet", 0.5): (0, 44, 226, 4018), ("quiet", 1.2): (16, 70, 577, 2722), ("quiet", 2.5): (62, 562, None, 1898)}


def faults(share, seed=7):
    """GitHub's events with `share` of them lost and as many sent twice, and one in ten up to a minute late, so that a
    job's start can come before the event that it was queued."""
    dice = random.Random(seed)

    def arrivals(event):
        if dice.random() < share:
            return []
        return [2 if dice.random() > 0.1 else dice.uniform(2, 60)] + ([dice.uniform(2, 120)] if dice.random() < share else [])
    return arrivals


class Replay(unittest.TestCase):
    def replay(self, case, github_seconds, events=None, fair=True, after=900, open_jobs=True):
        held = json.loads((ROOT / "scripts" / "fixtures" / f"app-runner-2026-12-22-{case}.json").read_text())
        with mock.patch.dict(R.LATENCY, dynamodb=0.1), mock.patch.dict(R.__dict__, GITHUB_SECONDS=github_seconds, POWER_OFF_SECONDS=30):
            pool = R.Pool(self, datetime.fromisoformat(held["start"].replace("Z", "+00:00")), open_jobs=open_jobs, events=events, fair=fair)
            R.Fleet(pool, lambda hosts, live_only: 0.2 if live_only else 0.85)
            peak, launch = [0], pool.ec2.run_instances

            def counted(**kw):
                answer = launch(**kw)
                peak[0] = max(peak[0], len(pool.live()))
                return answer
            pool.ec2.run_instances = counted
            pool.stale_runs([n * 60 - 86400 for n in range(60)])
            jobs = [pool.add(R.Job(job_id, size, created, seconds, repo="dolphin-labs-hq/" + repo, run=run))
                    for job_id, repo, run, size, created, seconds, *_ in held["jobs"]]
            self.watch(pool, held["end"] + after)
            pool.schedule(held["end"] + after)
            pool.run(held["end"])
            pool.counted_calls = len(pool.calls)
            pool.run(held["end"] + after)
        self.assertEqual(pool.lines("FAILED"), [])
        self.assertLessEqual(peak[0], 31, "the pool's cap")
        if open_jobs:
            self.assertEqual([j.id for j in jobs if j.started is None], [])
        pool.waits = [j.started - (j.created - pool.epoch) for j in jobs if j.started is not None]
        pool.idle = [i["InstanceId"] for i in pool.ec2.instances if i["InstanceId"] not in pool.used]
        return pool

    def watch(self, pool, end):
        """pool.forgotten: {job: the longest it went, in seconds, with no machine on its way and a place free for it}. Of the
        jobs without a machine, as many as there are places free have one: `lq` first, then the oldest, as they are launched."""
        pool.forgotten, since = {}, {}

        def look():
            live = pool.live()
            coming = [pool.size(host) for host in live if host not in pool.used]   # GitHub will give each to the oldest
            lacking = []
            for job in sorted((j for j in pool.jobs.values() if j.status == "queued" and getattr(j, "size", None) in R.SIZES),
                              key=lambda j: (j.size != "lq", j.created, j.id)):
                if job.size in coming:
                    coming.remove(job.size)
                else:
                    lacking.append(job.id)
            lacking = lacking[:max(0, 31 - len(live))]
            for job in set(since) - set(lacking):
                del since[job]
            for job in lacking:
                pool.forgotten[job] = max(pool.forgotten.get(job, 0), pool.t() - since.setdefault(job, pool.t()))
        for t in range(0, end, 5):
            pool.clock.at(pool.epoch + t, look)


class NineCasesTests(Replay):
    def compare(self, case):
        for speed in (0.5, 1.2, 2.5):
            with self.subTest(case=case, github_seconds=speed):
                pool = self.replay(case, speed)
                over, mean, longest, calls = TICK[case, speed]
                self.assertLessEqual(sum(w > 300 for w in pool.waits), over)
                self.assertLess(statistics.mean(pool.waits), 0.85 * mean)
                self.assertLess(max(pool.waits), min(longest or 550, 550))
                # At its slowest GitHub kept the tick from making the calls it wanted: what it made at 0.5 s is the measure.
                self.assertLess(pool.counted_calls, TICK[case, 0.5][3] if speed > 0.5 else calls)
                self.assertEqual(pool.idle, [], "every machine found a job")

    def test_the_jobs_whose_machines_were_taken(self):
        self.compare("stolen")

    def test_the_burst(self):
        self.compare("burst")

    def test_the_quiet_hour(self):
        self.compare("quiet")


class EveningTests(Replay):
    def test_jobs_refused_by_a_full_pool_are_tried_again_when_a_place_is_free(self):
        """With the switch off (the tick), jobs are left without a machine for over 3 minutes while there is a place for them,
        as on that evening; with the list, none is. Over six runs at each speed of GitHub main at 0e7953b left 7 to 47 so,
        and the tick 7 to 48; over 24 runs at each the longest with the list was 125 s."""
        for speed in (0.5, 1.2, 2.5):
            with self.subTest(github_seconds=speed):
                tick, pool = (self.replay("evening", speed, open_jobs=on) for on in (False, True))
                for each in (tick, pool):
                    self.assertGreater(len({line[2].split("; job ")[1].split()[0] for line in each.lines("pool cap of 31 hosts; job")}), 20)
                self.assertGreater(sum(s > 180 for s in tick.forgotten.values()), 5, "the case this is about")
                self.assertEqual({job: s for job, s in pool.forgotten.items() if s > 180}, {})
                self.assertLess(max(pool.waits), 750)
                self.assertEqual(pool.idle, [])


class LostEventsTests(Replay):
    def test_events_lost_doubled_and_out_of_order(self):
        """One in twenty lost, as many doubled, one in ten late."""
        for case, longest in (("stolen", 650), ("burst", 550), ("quiet", 350)):
            with self.subTest(case=case):
                pool = self.replay(case, 1.2, events=faults(0.05))
                over, mean, *_ = TICK[case, 1.2]
                self.assertLessEqual(sum(w > 300 for w in pool.waits), over)
                self.assertLess(statistics.mean(pool.waits), mean)
                self.assertLess(max(pool.waits), longest)
                self.assertEqual(pool.idle, [])

    def test_a_job_that_nobody_told_us_of_is_found_within_minutes_among_80_runs(self):
        for speed in (0.5, 1.2, 2.5):
            with self.subTest(github_seconds=speed), mock.patch.dict(R.__dict__, GITHUB_SECONDS=speed):
                pool = R.Pool(self, open_jobs=True, events=lambda event: [])
                pool.stale_runs([n * 60 - 86400 for n in range(70)])
                for n in range(10):
                    pool.jobs[500 + n] = R.Job(500 + n, "l", pool.epoch - 60, 9000)
                pool.schedule(3000)
                pool.run(1200)
                jobs = [pool.add(R.Job(1 + n, "lq", 1210 + 100 * n, 60)) for n in range(6)]
                pool.run(3000)
                self.assertLess(max(j.started - (j.created - pool.epoch) for j in jobs), 300)

    def test_the_reconcile_gets_through_the_runs(self):
        """It finished 3 of 41 rounds on 2026-12-22. A round may leave some to the next one, but none for long."""
        for speed, share in ((0.5, 0.9), (1.2, 0.9), (2.5, 0.6)):
            with self.subTest(github_seconds=speed):
                rounds = [int(line[2].split("; ")[1].split()[0]) for line in self.replay("stolen", speed).lines(f"{R.LABS}: read")]
                self.assertGreater(sum(left == 0 for left in rounds) / len(rounds), share)


class LongGoneTests(Replay):
    def test_an_entry_for_a_job_that_is_gone_starts_no_machine(self):
        pool = R.Pool(self, open_jobs=True)
        at = str(pool.epoch - 600)
        for n in range(20):   # GitHub knows none of them
            key = f"{R.LABS}#{900 + n}"
            pool.dynamo.items["__open__", key] = {"repo": {"S": "__open__"}, "job": {"S": key}, "size": {"S": "lq"}, "created": {"S": at},
                                                  "ttl": {"N": at}, "seen": {"S": at},
                                                  **{k: {"S": "0"} for k in ("sent", "tries", "failures", "failed", "asked", "again", "born")}}
        pool.schedule(300)
        pool.run(300)
        self.assertEqual(pool.ec2.launched, [])
        self.assertEqual([key for repo, key in pool.dynamo.items if repo == "__open__"], [])

    def test_a_pool_where_github_picks_any_job_wastes_no_machine(self):
        pool = self.replay("stolen", 1.2, fair=False)
        self.assertLessEqual(len(pool.idle), 2)


if __name__ == "__main__":
    unittest.main(buffer=True)
