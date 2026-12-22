#!/usr/bin/env python3
"""App runners: what the controller did with every Dolphin job of 2026-12-22 08:10 to 08:43, replayed (ejc3/aws#1435).

Runs the real runner-app/app_runner.py in a small simulation of what surrounds it: GitHub (which gives a job to whichever
registered host of its size is free, not to the host launched for it), EC2 and DynamoDB (the fakes of
scripts/test-app-runner.py), and Lambda (ten delivery slots, one slot the reconcile and the tick share, each a module of
its own, running at the same time on one simulated clock). Every call takes simulated time, so a scan runs out of its
share as it does live. Nothing here touches AWS or GitHub.
"""
import heapq
import importlib.util
import itertools
import json
import os
import random
import re
import sys
import threading
import types
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "scripts" / "fixtures" / "app-runner-2026-12-22.json"

_spec = importlib.util.spec_from_file_location("test_app_runner_helpers", ROOT / "scripts" / "test-app-runner.py")
T = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(T)

LABS, MAPS = T.DOLPHIN, "dolphin-labs-hq/dolphin-maps"
SIZES = {"l": ["c7a.8xlarge"], "lq": ["c7a.8xlarge"], "lp": ["c7a.8xlarge"], "s": ["c7a.2xlarge"]}
VCPUS = {"l": 32, "lq": 32, "lp": 32, "s": 8}
GROUP_ID = 3


def repo_config(repo, label, group="", **extra):
    return {"label": label, "max": 128, "max_vcpus": None, "throttled_max": 8, "budget_group": group, "sizes": SIZES,
            "vcpus": VCPUS, "pat_secret": f"github-runner/repo-pat/{repo}", **extra}


# As served: the Dolphin pool's repos, and others whose turns take a share of each round's time.
REPOS = {LABS: repo_config(LABS, "dolphin", "dolphin"), MAPS: repo_config(MAPS, "dolphin", "dolphin"),
         T.FILMS: repo_config(T.FILMS, "dolphin", "dolphin"), T.COLTON: repo_config(T.COLTON, "cc-games", max=8),
         T.IMAGINE: repo_config(T.IMAGINE, "imagine")}
BUDGET = {"dolphin": {"daily_usd": 240, "capacity_days": 2, "burst_max": 128, "burst_max_vcpus": 1024, "lookahead_hours": 2,
                      "reserve_fraction": 0.15, "resume_fraction": 0.30, "throttled_vcpus": 68}}
ENV = {"REPOS": json.dumps(REPOS), "REPO_SHARED": "{}", "BUDGET_GROUPS": json.dumps(BUDGET),
       "DOLPHIN_POOL_GROUP_ID": str(GROUP_ID), "DOLPHIN_POOL_REPOS": json.dumps([LABS, MAPS, T.FILMS])}
# Seconds each call takes, near what the logs show: a decision holds its lock about 3 s, a launch takes about 6 s in all.
LATENCY = {"dynamodb": 0.03, "ec2": 0.6, "ssm": 0.1, "secretsmanager": 0.05, "cloudwatch": 0.05}
GITHUB_SECONDS, RUN_INSTANCES_SECONDS = 0.4, 1.5
BOOT_SECONDS = 19        # EC2's launch time to the job's start: a median of 21 s over 129 hosts of 2026-12-22, assignment included
POWER_OFF_SECONDS = 20   # a job's end to its host leaving `running`
SHUTDOWN_SECONDS = 5
MAC = ["self-hosted", "macOS", "ios-pool", "ios-simulator"]


class Clock:
    """Simulated time. Invocations are threads, of which one runs at a time: a call that takes time hands over to
    whatever is due first."""

    def __init__(self, start):
        self.now, self.due, self.order = float(start), [], itertools.count()
        self.back = threading.Event()

    def at(self, when, what):
        heapq.heappush(self.due, (max(when, self.now), next(self.order), what))

    def sleep(self, seconds):
        me = threading.Event()
        self.at(self.now + seconds, me)
        self.back.set()
        me.wait()

    def start(self, body):
        def run():
            try:
                body()
            finally:
                self.back.set()
        thread = threading.Thread(target=run, daemon=True)
        self.back.clear()
        thread.start()
        self.back.wait()

    def run_until(self, end):
        while self.due and self.due[0][0] <= end:
            self.now, _, what = heapq.heappop(self.due)
            if isinstance(what, threading.Event):
                self.back.clear()
                what.set()
                self.back.wait()
            else:
                what()
        self.now = max(self.now, end)


class Job:
    def __init__(self, job_id, size, created, seconds, repo=LABS, run=None, cancelled=None, labels=None):
        self.id, self.size, self.created, self.seconds, self.repo = job_id, size, created, seconds, repo
        self.run, self.cancelled = run or job_id + 10 ** 6, cancelled
        self.labels = labels or ["self-hosted", "dolphin", size]
        self.status, self.host, self.started, self.launched = "queued", None, None, []

    def record(self):
        return {"id": self.id, "status": self.status, "created_at": iso(self.created), "labels": self.labels,
                "runner_name": self.host, "run_id": self.run, "name": f"job {self.id}"}


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Pool:
    """GitHub, EC2, DynamoDB and Lambda around the controller. Times are seconds from `start`."""

    def __init__(self, test, start=datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc), cap=31):
        self.epoch, self.clock = int(start.timestamp()), Clock(int(start.timestamp()))
        self.jobs, self.log, self.calls, self.cap, self.modules = {}, [], [], cap, 0
        self.ec2, self.ssm, self.dynamo, self.cloudwatch = T.FakeEC2(), T.FakeSSM(), T.FakeDynamo(), T.FakeCloudWatch()
        self.secrets = T.FakeSecrets({f"github-runner/repo-pat/{r}": f"PAT-{r}" for r in REPOS})
        self.nonces = itertools.count(1)
        self.runners = {}          # host -> the job it runs, or None: registered and free
        self.slots = {"deliver": 10, "poll": 1}
        self.queue = {"deliver": [], "poll": []}
        self.spare_modules = {"deliver": [], "poll": []}
        run_instances = self.ec2.run_instances

        def launch(**kw):
            answer = run_instances(**kw)
            host = answer["Instances"][0]["InstanceId"]
            instance = next(i for i in self.ec2.instances if i["InstanceId"] == host)
            instance["LaunchTime"] = datetime.fromtimestamp(self.clock.now, timezone.utc)
            job = next(t["Value"] for t in instance["Tags"] if t["Key"] == "JobId")
            if int(job) in self.jobs:
                self.jobs[int(job)].launched.append((self.t(), host))
            self.clock.at(self.clock.now + BOOT_SECONDS, lambda: self.register(host, job))
            return answer
        self.ec2.run_instances = launch
        self.ec2.terminate_instances = lambda InstanceIds: [self.power_off(i) for i in InstanceIds]
        self.env = dict(T.ENV, **ENV)
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        test.addCleanup(patcher.stop)

    def t(self):
        return self.clock.now - self.epoch

    # ---- jobs
    def add(self, job, webhook=True):
        job.created += self.epoch
        job.cancelled = None if job.cancelled is None else job.cancelled + self.epoch
        self.clock.at(job.created, lambda: self.queued(job, webhook))
        return job

    def queued(self, job, webhook):
        self.jobs[job.id] = job
        self.assign()
        if webhook:
            event = {"repo": job.repo, "action": "queued",
                     "workflow_job": {"id": job.id, "run_id": job.run, "labels": job.labels}}
            self.clock.at(self.clock.now + 2, lambda: self.invoke("deliver", event))
        if job.cancelled is not None:
            self.clock.at(job.cancelled, lambda: job.status == "queued" and setattr(job, "status", "completed"))

    def stale_runs(self, created, empty=10):
        """What stood in GitHub's queued list ahead of new runs: runs whose Mac jobs wait for a Mac, and (the oldest)
        runs that hold no job at all. `created`: seconds from the start, for each."""
        for n, at in enumerate(created):
            run, at = 1000 + n, self.epoch + at
            job = (types.SimpleNamespace(repo=LABS, run=run, created=at, empty=True, status="queued") if n < empty
                   else Job(run, "mac", at, 0, run=run, labels=MAC))
            self.clock.at(at, lambda run=run, job=job: self.jobs.__setitem__(-run, job))

    def size(self, host):
        return next(t["Value"] for t in self.instance(host)["Tags"] if t["Key"] == "Size")

    def instance(self, host):
        return next(i for i in self.ec2.instances if i["InstanceId"] == host)

    def register(self, host, job):
        if self.instance(host)["State"]["Name"] != "pending":
            return
        self.instance(host)["State"]["Name"] = "running"
        self.runners[host] = None
        self.assign()

    def assign(self):
        """GitHub gives the oldest queued job of a size to a free host of that size, whatever job it was launched for."""
        for host in [h for h, job in self.runners.items() if job is None]:
            waiting = [j for j in self.jobs.values() if j.status == "queued" and getattr(j, "size", None) == self.size(host)]
            if waiting:
                job = min(waiting, key=lambda j: (j.created, j.id))
                job.status, job.host, job.started, self.runners[host] = "in_progress", host, self.t(), job
                self.clock.at(self.clock.now + job.seconds, lambda job=job, host=host: self.finish(job, host))

    def finish(self, job, host):
        job.status = "completed"
        self.clock.at(self.clock.now + POWER_OFF_SECONDS, lambda: self.power_off(host))

    def power_off(self, host):
        if self.instance(host)["State"]["Name"] not in ("pending", "running"):
            return
        self.runners.pop(host, None)
        self.instance(host)["State"]["Name"] = "shutting-down"
        self.clock.at(self.clock.now + SHUTDOWN_SECONDS, lambda: self.instance(host)["State"].update(Name="terminated"))

    def live(self):
        return [i["InstanceId"] for i in self.ec2.instances if i["State"]["Name"] in ("pending", "running")]

    # ---- GitHub
    def github(self, module, method, path, token, body=None):
        if not module.HANDOFF[0] and module.out_of_time():
            raise module.OutOfTime(path)
        module.GITHUB_CALLS[0] += 1
        self.calls.append((self.t(), method, path))
        self.clock.sleep(GITHUB_SECONDS)
        if path.endswith("/generate-jitconfig"):
            return {"runner": {"name": body["name"]}, "encoded_jit_config": "a2V5"}
        if path.startswith(f"/orgs/dolphin-labs-hq/actions/runner-groups/{GROUP_ID}/runners?"):
            return {"runners": [{"id": n, "name": h, "status": "online", "busy": job is not None, "runner_group_id": GROUP_ID,
                                 "labels": [{"name": "dolphin"}]} for n, (h, job) in enumerate(self.runners.items())]}
        repo = re.match(r"/repos/([^/]+/[^/]+)/", path + "/")
        repo = repo and repo.group(1)
        m = re.search(r"/actions/jobs/(\d+)$", path)
        if m:
            if int(m.group(1)) not in self.jobs:
                raise urllib.error.HTTPError(path, 404, "gone", {}, None)
            return self.jobs[int(m.group(1))].record()
        m = re.search(r"/actions/runs/(\d+)/jobs\?", path)
        if m:
            return {"jobs": [j.record() for j in self.jobs.values() if j.run == int(m.group(1)) and not getattr(j, "empty", False)]}
        m = re.search(r"/actions/runs\?status=(\w+)&per_page=100&page=(\d+)", path)
        if m:
            runs = {}
            for j in self.jobs.values():
                if j.repo == repo:
                    runs.setdefault(j.run, []).append(j)
            listed = []
            for run, held in runs.items():
                states = {j.status for j in held}
                state = "completed" if states == {"completed"} else "queued" if states == {"queued"} else "in_progress"
                if state == m.group(1):
                    listed.append({"id": run, "status": state, "created_at": iso(min(j.created for j in held)),
                                   # the least GitHub does: it can leave updated_at behind when it adds a job to a run
                                   "updated_at": iso(min(j.created for j in held))})
            listed.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
            page = int(m.group(2))
            return {"total_count": len(listed), "workflow_runs": listed[(page - 1) * 100:page * 100]}
        return {"runners": []} if "/actions/runners?" in path else {}

    # ---- Lambda
    def module(self, kind):
        """A Lambda container: the controller's module, its calls taking simulated time."""
        if self.spare_modules[kind]:
            return self.spare_modules[kind].pop()
        clock, fakes = self.clock, {"ec2": self.ec2, "ssm": self.ssm, "secretsmanager": self.secrets,
                                    "dynamodb": self.dynamo, "cloudwatch": self.cloudwatch}

        class Slow:
            def __init__(self, name):
                self._name = name

            def __getattr__(self, attr):
                value = getattr(fakes[self._name], attr)
                if attr.startswith("_") or isinstance(value, type) or not callable(value):
                    return value
                seconds = RUN_INSTANCES_SECONDS if attr == "run_instances" else LATENCY[self._name]

                def call(*args, **kwargs):
                    clock.sleep(seconds)
                    return value(*args, **kwargs)
                return call

        boto3 = types.ModuleType("boto3")
        boto3.client = lambda name, region_name=None, config=None: T.Hooked(Slow(name))
        config = types.ModuleType("botocore.config")
        config.Config = lambda **kw: types.SimpleNamespace(**kw)
        with mock.patch.dict(sys.modules, {"boto3": boto3, "botocore": types.ModuleType("botocore"), "botocore.config": config}), \
                mock.patch.dict(os.environ, self.env):
            spec = importlib.util.spec_from_file_location("app_runner_simulated", T.APP)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        module.now = lambda: datetime.fromtimestamp(clock.now, timezone.utc)
        module.time = types.SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now, sleep=clock.sleep)
        module.github = lambda *args, **kwargs: self.github(module, *args, **kwargs)
        self.modules += 1
        module.random = random.Random(self.modules)
        module.org_pool_token = lambda cfg: "ORG"
        module.DOLPHIN_GROUP_MAX_HOSTS = self.cap
        module.uuid = types.SimpleNamespace(uuid4=lambda: types.SimpleNamespace(hex=f"{next(self.nonces):032x}"))
        module.print = lambda *args, **kwargs: self.log.append((round(self.t()), kind, " ".join(map(str, args))))
        return module

    def invoke(self, kind, event):
        self.queue[kind].append(event)
        self.dispatch(kind)

    def dispatch(self, kind):
        while self.slots[kind] and self.queue[kind]:
            self.slots[kind] -= 1
            event, end = self.queue[kind].pop(0), self.clock.now + 120
            context = types.SimpleNamespace(get_remaining_time_in_millis=lambda end=end: (end - self.clock.now) * 1000)

            def body(event=event, context=context):
                module = self.module(kind)
                try:
                    module.handler(event, context)
                except Exception as error:
                    self.log.append((round(self.t()), kind, f"FAILED {type(error).__name__}: {error}"))
                self.spare_modules[kind].append(module)
                self.slots[kind] += 1
                self.clock.at(self.clock.now, lambda: self.dispatch(kind))
            self.clock.start(body)

    def schedule(self, end, tick=60, reconcile=120):
        """EventBridge's rules, from the first whole minute to `end`."""
        for t in range(0, int(end), 60):
            if reconcile and t % reconcile == 0:
                self.clock.at(self.epoch + t, lambda: self.invoke("poll", {"reconcile": True}))
            if tick and t % tick == 0:
                self.clock.at(self.epoch + t + 1, lambda: self.invoke("poll", {"tick": True}))

    def run(self, until):
        self.clock.run_until(self.epoch + until)

    def lines(self, text):
        return [line for line in self.log if text in line[2]]


class ReplayTests(unittest.TestCase):
    def test_the_merge_queue_tick_whose_host_took_a_refused_sibling(self):
        """Job 157491837235, the dolphin-labs merge queue's tick, was queued at 08:36. Its host ran 157489708907, refused at
        the cap at 08:33 and not tried again, and powered off; nothing launched for the tick until its run was cancelled at
        08:42, and the queue opened no batch until then.

        The fixture holds when GitHub queued each job, its size and how long it ran; which host a job gets, when the pool is
        full and what is refused follow from those. What the records do not hold is set here: how long a call takes
        (LATENCY), and POWER_OFF_SECONDS, chosen so that 157489708907 is refused when the log says it was. At 20, 30 and 45 s
        the controllers before and after #1445 lose the tick as it was lost; at 5 s they do not."""
        case = json.loads(FIXTURE.read_text())
        pool = Pool(self, datetime.fromisoformat(case["start"].replace("Z", "+00:00")))
        pool.stale_runs(case["old_runs"])
        for job_id, repo, run, size, created, seconds, cancelled in case["jobs"]:
            pool.add(Job(job_id, size, created, seconds or 60, repo="dolphin-labs-hq/" + repo, run=run, cancelled=cancelled))
        pool.schedule(case["end"])
        pool.run(case["end"])
        refused, tick = (pool.jobs[case["named"][job]] for job in ("157489708907", "157491837235"))
        self.assertTrue(pool.lines(f"pool cap of 31 hosts; job {refused.id} waits"), "the case this is about")
        for job in (refused, tick):
            self.assertIsNotNone(job.started, f"job {job.id} was never given a runner; launches for it: {job.launched}")
        self.assertLess(refused.started - (refused.created - pool.epoch), 180)
        self.assertLess(tick.started - (tick.created - pool.epoch), 60)
        self.assertEqual(pool.lines("FAILED"), [])


class OldRunTests(unittest.TestCase):
    """More old runs than a tick has calls for stand at the head of GitHub's queued list."""

    def pool(self, old=71):
        pool = Pool(self)
        pool.stale_runs([n * 60 - 86400 for n in range(old)])
        return pool

    def quiet(self, pool):
        return json.loads(pool.dynamo.state["quiet/" + LABS]["runs"]["S"])

    def test_a_slow_github_does_not_keep_new_jobs_behind_the_old_runs(self):
        with mock.patch.dict(globals(), GITHUB_SECONDS=1.2):
            pool = self.pool()
            pool.schedule(9000, reconcile=0)
            pool.run(6000)
            self.assertGreater(len(self.quiet(pool)), 60)
            job = pool.add(Job(1, "lq", 6010, 60), webhook=False)
            pool.run(6010 + 240)
            self.assertIsNotNone(job.started)

    def test_a_new_run_between_two_stages_does_not_rest(self):
        """Its next job of ours may take another job's host, which only reading the run shows."""
        pool = self.pool(old=0)
        pool.stale_runs([0], empty=0)
        pool.schedule(900, reconcile=0)
        pool.run(900)
        self.assertNotIn("quiet/" + LABS, pool.dynamo.state)

    def test_a_tick_goes_on_from_where_the_last_one_stopped(self):
        pool = self.pool()
        pool.schedule(420, reconcile=0)
        pool.run(50)
        self.assertTrue(pool.lines("runs still to read"))
        first = len(self.quiet(pool))
        self.assertGreater(first, 0, "stored although the time to find jobs had run out")
        pool.run(420)
        self.assertGreaterEqual(len(self.quiet(pool)), 3 * first)

    def test_a_job_whose_webhook_was_lost_is_found(self):
        pool = self.pool()
        pool.schedule(1500, reconcile=0)
        job = pool.add(Job(1, "lq", 1210, 60), webhook=False)
        pool.run(1210 + 150)
        self.assertIsNotNone(job.started, "by the first ticks after it: the old runs have been read")

    def test_a_job_whose_host_was_taken_gets_another(self):
        pool = self.pool()
        pool.schedule(1800, reconcile=0)
        older = pool.add(Job(1, "lq", 1210, 1200), webhook=False)
        younger = pool.add(Job(2, "lq", 1211, 60))   # delivered at once: its host is up before a tick finds the older job
        pool.run(1500)
        self.assertEqual(older.host, younger.launched[0][1], "GitHub gave the younger job's host to the older one")
        self.assertIsNotNone(younger.started, "not after the 20 minutes the older job runs")

    def test_a_host_taken_by_a_job_in_a_quiet_run_does_not_cover_its_own_job(self):
        pool = self.pool()
        pool.schedule(4000, reconcile=0)
        pool.run(1500)
        self.assertIn("1030", self.quiet(pool))
        older = pool.add(Job(1, "lq", 1510, 1500, run=1030), webhook=False)
        younger = pool.add(Job(2, "lq", 1511, 60))
        pool.run(1511 + 150)
        self.assertEqual(older.host, younger.launched[0][1], "GitHub gave the younger job's host to the older one")
        self.assertIsNotNone(younger.started, "the older job's run is in progress now, so the next tick read it")
        self.assertEqual(len(younger.launched), 2, "one host more, not one a tick")

    def test_an_old_run_in_progress_behind_a_backlog_is_read(self):
        """Thirty newer runs in progress and five queued at the cap: more than a tick can read."""
        pool = self.pool(old=0)
        pool.cap = 30
        pool.stale_runs([-7200], empty=0)
        done = Job(999, "mac", pool.epoch - 7200, 0, run=1000, labels=MAC)   # so GitHub lists run 1000 as in progress
        done.status = "completed"
        pool.jobs[-999] = done
        for n in range(30):
            pool.add(Job(100 + n, "l", 1 + n, 9000))
        for n in range(5):
            pool.add(Job(200 + n, "l", 200 + n, 9000))
        pool.schedule(1500, reconcile=0)
        pool.run(900)
        pool.calls.clear()
        pool.run(1500)
        reads = [900] + [c[0] for c in pool.calls if "/actions/runs/1000/jobs" in c[2]] + [1500]
        self.assertLess(max(b - a for a, b in zip(reads, reads[1:])), 240, "it takes its turn: no run goes unread for 4 minutes")

    def new_job_in_an_old_run(self, pool, seconds):
        """A job in run 1030, whose updated_at stays as it was; whether it got a host within `seconds`."""
        pool.jobs[7] = Job(7, "lq", pool.clock.now, 60, run=1030)
        pool.run(pool.t() + seconds)
        return pool.jobs[7].launched

    def test_a_new_job_in_an_old_run_is_found_although_github_does_not_mark_the_run_as_changed(self):
        pool = self.pool()
        pool.schedule(4000, reconcile=0)
        pool.run(1500)
        self.assertTrue(self.new_job_in_an_old_run(pool, 20 * 60))

    def test_a_long_backlog_does_not_keep_the_old_runs_from_being_read_again(self):
        pool = self.pool(old=20)
        pool.cap = 2
        pool.schedule(6000, reconcile=0)
        pool.run(900)
        for n in range(2):
            pool.add(Job(100 + n, "l", pool.t(), 9000))
        for n in range(40):
            pool.add(Job(200 + n, "l", pool.t() + 5, 60))
        pool.run(1200)
        before = {run: read for run, (_, read, _) in self.quiet(pool).items()}
        self.assertEqual(len(before), 20)
        pool.run(1200 + 30 * 60 + 25 * 60)
        self.assertEqual([run for run, (_, read, _) in self.quiet(pool).items() if read == before.get(run)], [])

    def test_a_quiet_run_behind_a_long_backlog_is_read_again(self):
        """The backlog's runs are the older ones here, so the quiet run stands after more runs than a tick can read."""
        pool = self.pool(old=0)
        pool.cap = 1
        for n in range(40):
            job = Job(200 + n, "l", pool.epoch - 90000 + n, 9000)
            pool.jobs[job.id] = job
        pool.stale_runs([-7200], empty=0)
        read = pool.epoch - 5 * 3600
        pool.dynamo.state["quiet/" + LABS] = {"group": {"S": "quiet/" + LABS},
                                              "runs": {"S": json.dumps({"1000": [iso(pool.epoch - 7200), read, read]})}}
        pool.schedule(300, reconcile=0)
        pool.run(300)
        self.assertGreater(self.quiet(pool)["1000"][1], read)

    def test_the_old_runs_cost_a_bounded_number_of_calls(self):
        pool = self.pool()
        pool.schedule(3000, reconcile=0)
        pool.run(1500)
        pool.calls.clear()
        pool.run(2100)
        reads = [c for c in pool.calls if re.search(r"/actions/runs/\d+/jobs", c[2])]
        self.assertLessEqual(len(reads), 10 * 6)

    def test_a_run_with_an_unfinished_job_of_ours_is_never_quiet(self):
        """Its job's start does not move updated_at, and the tick must see which host runs it."""
        pool = self.pool(old=0)
        pool.add(Job(1, "lq", 0, 3000))
        pool.schedule(900, reconcile=0)
        pool.run(900)
        self.assertNotIn("quiet/" + LABS, pool.dynamo.state)


class TakenHostTests(unittest.TestCase):
    def test_no_job_waits_five_minutes_with_room_in_the_pool(self):
        """2026-12-22, 11:22 to 12:42: no tick of 71 read dolphin-labs' queue to the end. Each started again at the oldest
        run and had 3 to 15 s for it, so most never came to the in-progress runs, which show whose host was taken. Job
        157647505689 lost its host at 12:32 and got the next one at 12:37:56, with 20 to 23 of the pool's 31 hosts up.

        The queue is as GitHub listed it at 12:43: 38 queued runs (10 with no job in them, 15 old and 13 young ones that wait
        for a Mac) and in-progress runs with jobs of ours. Every 90 s a job whose webhook was lost takes a newer job's host."""
        pool = Pool(self)
        pool.stale_runs([-20000 * 60 + n for n in range(10)] + [-(60 + 30 * n) * 60 for n in range(15)])
        for n in range(13):
            pool.add(Job(5000 + n, "mac", 60 * n - 700, 0, labels=MAC), webhook=False)
        for n in range(12):   # runs with one long job of ours each
            pool.add(Job(3000 + n, "s", 5 * n, 3000))
        taken = []
        for n in range(16):
            at = 700 + 90 * n
            pool.add(Job(2 * n + 1, "lq", at, 240), webhook=False)
            taken.append(pool.add(Job(2 * n + 2, "lq", at + 1, 60)))
        with mock.patch.dict(globals(), GITHUB_SECONDS=0.5):
            pool.schedule(3000)
            pool.run(3000)
        self.assertEqual(pool.lines("cap of"), [], "the pool had room")
        waits = sorted(round((job.started if job.started is not None else pool.t()) - (job.created - pool.epoch))
                       for job in pool.jobs.values() if isinstance(job, Job) and job.size == "lq")
        ticks = [int(line[2].rsplit("; ", 1)[1].split()[0]) for line in pool.lines(f"{LABS}: tick {{")]
        if os.environ.get("SHOW"):
            print("waits", waits, "calls", sum(ticks) / len(ticks), max(ticks), "all calls", len(pool.calls), file=sys.stderr)
        self.assertLess(waits[-1], 300)
        self.assertLess(max(self.with_room(pool)), 300, "the alarm's metric")

    def with_room(self, pool):
        """What the ticks published as WaitingWithRoomSeconds for the Dolphin pool."""
        return [d["Value"] for _, data in pool.cloudwatch.metrics for d in data if d["MetricName"] == "WaitingWithRoomSeconds"
                and d["Dimensions"] == [{"Name": "Label", "Value": "dolphin"}]]

    def test_the_wait_with_room_counts_from_the_last_time_the_pool_was_full(self):
        pool = Pool(self, cap=6)
        for n in range(6):   # the pool, full until about 900
            pool.add(Job(100 + n, "lq", 10, 850))
        late = pool.add(Job(1, "lq", 100, 60))
        pool.schedule(1300)
        pool.run(1300)
        self.assertGreater(late.started, 800)
        self.assertLess(max(self.with_room(pool)), 200, "it waited for a full pool, which is not a fault")

    def test_a_job_nothing_launches_for_raises_the_wait_with_room(self):
        pool = Pool(self)
        broken = type("Refused", (Exception,), {})()
        broken.response = {"Error": {"Code": "InsufficientInstanceCapacity"}}

        def refuse(**kw):
            raise broken
        pool.ec2.run_instances = refuse
        pool.add(Job(1, "lq", 10, 60))
        pool.schedule(600)
        pool.run(600)
        self.assertGreater(max(self.with_room(pool)), 300)


class Fleet:
    """EC2's listing as a decision may see it: as it was when the call began, without the hosts launched less than `lag()`
    seconds before (EC2 can take a while to list a launch), and taking `seconds(hosts, live only)` to answer."""

    def __init__(self, pool, seconds, lag=lambda: 0.0):
        self.seconds, self.lag, self.lags = seconds, lag, {}
        inner = pool.ec2.get_paginator
        fleet = self

        class Pages:
            def paginate(self, **kwargs):
                live_only = any(f["Name"] == "instance-state-name" for f in kwargs.get("Filters", []))
                at, seen = pool.clock.now, []
                for page in inner("describe_instances").paginate(**kwargs):
                    for r in page["Reservations"]:
                        seen += [dict(i, State=dict(i["State"])) for i in r["Instances"]
                                 if at - i["LaunchTime"].timestamp() >= fleet.lags.setdefault(i["InstanceId"], fleet.lag())]
                pool.clock.sleep(fleet.seconds(len(seen), live_only))
                yield {"Reservations": [{"Instances": seen}]}
        pool.ec2.get_paginator = lambda name: Pages()


class BurstTests(unittest.TestCase):
    def test_a_burst_of_43_jobs_is_not_turned_away_at_the_lock(self):
        """2026-12-22 11:20 (#1465): 43 `lq` jobs were queued within 85 s, 21 decisions gave up on the lock, held 2.9 s each
        for the listing of 400 hosts, and 24 of the jobs waited over 5 minutes.

        The fixture's jobs of 11:15 to 11:27 have GitHub's times; the others are taken from the launches logged, each queued
        6 s before and running as long as a job of its size did. `burst` has the real wait of each of the 43. The listing's
        time is set so that the code of that time holds the lock 2.7 s: it then gives up 20 times, and 24 jobs wait."""
        case = json.loads((FIXTURE.parent / "app-runner-2026-12-22-burst.json").read_text())
        pool = Pool(self, datetime.fromisoformat(case["start"].replace("Z", "+00:00")))
        Fleet(pool, lambda hosts, live_only: 0.2 if live_only else 0.85)
        pool.stale_runs([n * 60 - 86400 for n in range(60)])
        peak, launch = [0], pool.ec2.run_instances

        def counted(**kw):
            answer = launch(**kw)
            peak[0] = max(peak[0], len(pool.live()))
            return answer
        pool.ec2.run_instances = counted
        for job_id, repo, run, size, created, seconds in case["jobs"]:
            pool.add(Job(job_id, size, created, seconds, repo="dolphin-labs-hq/" + repo, run=run))
        pool.schedule(case["end"])
        with mock.patch.dict(LATENCY, dynamodb=0.1):
            pool.run(case["end"])
        self.assertEqual(pool.lines("FAILED"), [])
        self.assertLessEqual(peak[0], 31, "the pool's cap")
        gave_up = [line for line in pool.lines("before the decision lock") + pool.lines("before a fleet listing fresh") if 1800 <= line[0] <= 2100]
        self.assertLessEqual(len(gave_up), 5)
        jobs = [pool.jobs[int(n)] for n in case["burst"]]
        self.assertTrue(all(job.started is not None for job in jobs))
        self.assertLessEqual(sum(job.started - (job.created - pool.epoch) > 300 for job in jobs), 13)


class RaceTests(unittest.TestCase):
    """Decisions run at once: ten deliveries, a tick and a reconcile, each call of random length, so that they interleave
    differently for each seed. No schedule may put up more hosts than the cap, or a second host for a job whose own host
    is still free or runs it (#1465: the fleet is listed before the decision lock)."""
    CAP = 6

    def race(self, seed):
        dice = random.Random(seed)
        pool = Pool(self, cap=self.CAP)
        Fleet(pool, lambda hosts, live_only: dice.uniform(0.1, 6) if dice.random() < 0.85 else dice.uniform(20, 100), lag=lambda: dice.choice((0, 0, 3, 15, 35)))
        faults, launch = [], pool.ec2.run_instances

        def checked(**kw):
            job = int(next(t["Value"] for t in kw["TagSpecifications"][0]["Tags"] if t["Key"] == "JobId"))
            for i in pool.ec2.instances:
                host, tags = i["InstanceId"], {t["Key"]: t["Value"] for t in i["Tags"]}
                if host in pool.live() and tags["JobId"] == str(job) and getattr(pool.runners.get(host), "id", job) == job:
                    faults.append(f"second host for job {job} at {pool.t():.1f}; {host} is its own")
            answer = launch(**kw)
            if len(pool.live()) > self.CAP:
                faults.append(f"{len(pool.live())} hosts live at {pool.t():.1f}")
            return answer
        pool.ec2.run_instances = checked
        latency = {name: 0.0 for name in LATENCY}
        for n in range(30):
            at = dice.choice((5, 5, 40, 70, 100)) + dice.random()
            job = pool.add(Job(n + 1, dice.choice(("lq", "lq", "l")), at, dice.choice((1, 5, 20, 90))))
            if dice.random() < 0.3:   # GitHub's delivery, twice
                event = {"repo": job.repo, "action": "queued", "workflow_job": {"id": job.id, "run_id": job.run, "labels": job.labels}}
                pool.clock.at(pool.epoch + at + dice.uniform(2, 60), lambda event=event: pool.invoke("deliver", event))
        pool.slots["poll"] = 2   # live they take turns; here they may meet
        pool.schedule(360)
        slept = pool.clock.sleep
        pool.clock.sleep = lambda seconds: slept(seconds if seconds else dice.uniform(0.01, 0.8))
        with mock.patch.dict(LATENCY, latency), mock.patch.dict(globals(), GITHUB_SECONDS=0.0, RUN_INSTANCES_SECONDS=0.0, BOOT_SECONDS=12):
            pool.run(360)
        return faults, len(pool.ec2.launched), pool

    def test_no_interleaving_passes_the_cap_or_launches_twice_for_a_job(self):
        launched = 0
        for seed in range(int(os.environ.get("RACES", "12"))):
            faults, hosts, pool = self.race(seed)
            self.assertEqual(faults, [], f"seed {seed}")
            # A listing that outlasts the round fails the round's bucket update, as it should: nothing else may fail.
            self.assertEqual([l for l in pool.lines("FAILED") if "reconcile failed for budget dolphin" not in l[2]], [], f"seed {seed}")
            launched += hosts
        self.assertGreater(launched, 12 * self.CAP, "the pool filled and refilled")


if __name__ == "__main__":
    unittest.main(buffer=True)
