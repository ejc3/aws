#!/usr/bin/env python3
"""App-repo runners (runner-app.tf, runner-app/): routing, launch, caps, reaping, bootstrap, front.

Runs the real runner-app/app_runner.py against fake EC2/SSM/Secrets Manager and a fake GitHub,
and the real front function (extracted from runner-webhook-front.tf) against a fake Lambda
client. Nothing here touches AWS or GitHub.
"""
import importlib.util
import base64
import contextlib
import gzip
import io
import math
import os
import json
import re
import subprocess
import sys
import tempfile
import textwrap
import time
import types
import unittest
from unittest import mock
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "runner-app" / "app_runner.py"
BOOTSTRAP = ROOT / "runner-app" / "bootstrap.sh"
APP_TF = (ROOT / "runner-app.tf").read_text()
FRONT_TF = (ROOT / "runner-webhook-front.tf").read_text()
AGENTS_MD_TF = (ROOT / "agents-md.tf").read_text()
REPOS_TF = (ROOT / "runner-repos.tf").read_text()

COLTON, DOLPHIN = "CoderColton/colton-games", "dolphin-labs-hq/dolphin-labs"
# ejc3/imagine shares its owner with ejc3/fcvm (the metal runners), so its separation from fcvm is tested by repository.
IMAGINE, FCVM = "ejc3/imagine", "ejc3/fcvm"
SIZES = {"xl": ["c7a.16xlarge", "c7i.16xlarge"], "l": ["c7a.8xlarge", "c7i.8xlarge"],
         "lq": ["c7a.8xlarge", "c7i.8xlarge"], "lp": ["c7a.8xlarge", "c7i.8xlarge"], "s": ["c7a.2xlarge"]}
# runner-app.tf's runner_app_size_vcpus, which every repo's config carries as `vcpus`.
VCPUS = {"xl": 64, "l": 32, "lq": 32, "lp": 32, "s": 8}
# Every repo's config carries `vcpus` and `max_vcpus` as Terraform passes them (null: no vCPU cap). These three have none;
# VcpuCapTests gives Imagine its vCPU cap.
REPOS = {
    COLTON: {"label": "cc-games", "max": 3, "max_vcpus": None, "pat_secret": f"github-runner/repo-pat/{COLTON}", "sizes": SIZES, "vcpus": VCPUS},
    DOLPHIN: {"label": "dolphin", "max": 3, "max_vcpus": None, "pat_secret": f"github-runner/repo-pat/{DOLPHIN}", "sizes": SIZES, "vcpus": VCPUS},
    IMAGINE: {"label": "imagine", "max": 3, "max_vcpus": None, "pat_secret": f"github-runner/repo-pat/{IMAGINE}", "sizes": SIZES, "vcpus": VCPUS},
}
# ejc3/constellation: a second ejc3 repo beside imagine, served only once its token gate is on (ConstellationTests).
CONSTELLATION = "ejc3/constellation"
CONSTELLATION_CFG = {"label": "constellation", "max": 3, "max_vcpus": None, "pat_secret": f"github-runner/repo-pat/{CONSTELLATION}",
                     "sizes": SIZES, "vcpus": VCPUS}
SUBNETS = [{"subnet_id": "subnet-c", "availability_zone": "us-west-1c"},
           {"subnet_id": "subnet-a", "availability_zone": "us-west-1a"}]
ENV = {"REPOS": json.dumps(REPOS), "LAUNCH_SUBNETS": json.dumps(SUBNETS), "SECURITY_GROUP_ID": "sg-app",
       "INSTANCE_PROFILE": "github-app-runner-profile", "RUNNER_ACCOUNT_ID": "123456789012",
       "CLAIMS_TABLE": "github-app-runner-claims", "RERUNS_TABLE": "github-app-runner-reruns",
       # No budget groups unless a test gives some (BudgetTests): every repo above is capped by its own caps alone.
       "BUDGET_TABLE": "github-app-runner-budget", "BUDGET_GROUPS": "{}",
       "VCPU_HOUR_USD": "0.027", "HOST_HOUR_USD": "0.016"}
NOW = datetime(2026, 9, 27, 16, 0, tzinfo=timezone.utc)


def launch_script(kwargs):
    """Decode the raw EC2 parameter as cloud-init does at boot."""
    return gzip.decompress(kwargs["UserData"]).decode()


class Refused(Exception):
    """A botocore-style ClientError: carries the EC2 error code where launch() reads it."""
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeEC2:
    def __init__(self):
        self.instances, self.launched, self.terminated, self.refuse = [], [], [], set()
        self.next = 1

    def get_paginator(self, name):
        fake = self

        class P:
            def paginate(self, Filters):
                want = {f["Name"]: f["Values"] for f in Filters}
                out = [i for i in fake.instances
                       if all(any(t["Key"] == k[4:] and t["Value"] in v for t in i["Tags"])
                              for k, v in want.items() if k.startswith("tag:"))
                       and i["State"]["Name"] in want.get("instance-state-name", [i["State"]["Name"]])]
                return [{"Reservations": [{"Instances": out}]}]
        return P()

    def run_instances(self, **kw):
        self.attempts = getattr(self, "attempts", []) + [kw]
        if getattr(self, "ambiguous", False):
            raise TimeoutError("Read timeout on endpoint URL")
        if getattr(self, "refuse_code", None):
            raise Refused(self.refuse_code)
        if kw["InstanceType"] in self.refuse:
            raise Refused("InsufficientInstanceCapacity")
        iid = "i-%017x" % self.next
        self.next += 1
        tags = kw["TagSpecifications"][0]["Tags"]
        if not getattr(self, "listing_lags", False):
            self.instances.append({"InstanceId": iid, "Tags": tags, "LaunchTime": NOW, "State": {"Name": "pending"},
                                   "ClientToken": kw["ClientToken"]})
        self.launched.append(kw)
        return {"Instances": [{"InstanceId": iid}]}

    def terminate_instances(self, InstanceIds):
        self.terminated += InstanceIds

    def describe_instances(self, InstanceIds):
        found = [i for i in self.instances if i["InstanceId"] in InstanceIds]
        if not found:
            raise Refused("InvalidInstanceID.NotFound")
        return {"Reservations": [{"Instances": found}]}

    def describe_images(self, Owners, Filters):
        """As EC2 answers: Owners by account id, each filter a match on any of its values. With `ignore_image_filters`, a
        listing that lets everything through, so the controller's own check is what is tested."""
        self.image_queries = getattr(self, "image_queries", []) + [{"Owners": Owners, "Filters": Filters}]
        if getattr(self, "image_error", None):
            raise self.image_error
        images = list(getattr(self, "images", []))
        if getattr(self, "ignore_image_filters", False):
            return {"Images": images}
        def matches(image, name, values):
            if name.startswith("tag:"):
                return any(t["Key"] == name[4:] and t["Value"] in values for t in image.get("Tags", []))
            return {"state": image.get("State"), "architecture": image.get("Architecture")}[name] in values
        return {"Images": [i for i in images if i["OwnerId"] in Owners
                           and all(matches(i, f["Name"], f["Values"]) for f in Filters)]}


# DynamoDB reserved words among the attribute names these tables use, as live DynamoDB answered on 2026-11-26
# ("Attribute name is a reserved keyword"). A bare one in any expression fails the call for real, so the fake fails too.
DYNAMO_RESERVED = {"called", "error", "name", "state", "status", "ttl"}
EXPRESSION_WORDS = {"and", "or", "not", "in", "set", "remove", "between", "attribute_exists", "attribute_not_exists",
                    "begins_with", "contains", "size", "if_not_exists", "list_append"}


def no_reserved(*expressions):
    for expression in expressions:
        for word in re.findall(r"(?<![:#\w])[A-Za-z_][A-Za-z0-9_]*", expression or ""):
            assert word.lower() in EXPRESSION_WORDS or word.lower() not in DYNAMO_RESERVED, (
                f"reserved word {word!r} used bare in {expression!r}: DynamoDB rejects it (use #name)")


class FakeDynamo:
    """The launch-claim table: a conditional put that only one caller can win. And the budget table: one item per group,
    a consistent get and a put conditional on the item's absence or its version. `conflicts` makes that many bucket
    writes lose to another writer, which `rival(item)` (when set) stands for by storing its own newer item first."""
    class exceptions:
        class ConditionalCheckFailedException(Exception):
            pass

    def __init__(self):
        self.items, self.deleted, self.queries = {}, [], []
        self.buckets, self.bucket_reads, self.bucket_writes, self.conflicts, self.rival = {}, [], [], 0, None
        self.reruns = {}
        self.waiting = {}
        # The controller's other items in the budget table: scan/<repo> (queue scan cursors), pools/refused, quiet/<repo> and queue/<repo>
        # (what the last reconcile left waiting, for the tick), and runs/<repo>.
        self.state = {}
        # The switch between the list of open jobs and the tick. Off in every test that does not turn it on.
        self.switch = {"group": {"S": "switch/open-jobs"}, "state": {"S": "off"}}

    @staticmethod
    def holds(condition, held):
        """Whether an item (None: there is none) meets a condition made of attribute_[not_]exists() terms."""
        no_reserved(condition)
        for term in condition.split(" AND ") if condition else []:
            absent, name = re.fullmatch(r"attribute_(not_)?exists\((\w+)\)", term).groups()
            if (name in (held or {})) == bool(absent):
                return False
        return True

    def put_rerun(self, Item, ConditionExpression, ExpressionAttributeValues, ExpressionAttributeNames):
        no_reserved(ConditionExpression)
        assert ConditionExpression == "attribute_not_exists(job)", ConditionExpression
        key = (Item["repo"]["S"], Item["job"]["S"])
        if key in self.reruns:
            raise self.exceptions.ConditionalCheckFailedException(key)
        self.reruns[key] = json.loads(json.dumps(Item))

    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression, ExpressionAttributeNames,
                    ExpressionAttributeValues):
        no_reserved(UpdateExpression, ConditionExpression)
        assert TableName == "github-app-runner-reruns" and ConditionExpression == "#s = :from", (TableName, ConditionExpression)
        key = (Key["repo"]["S"], Key["job"]["S"])
        held = self.reruns.get(key)
        if held is None or held[ExpressionAttributeNames["#s"]]["S"] != ExpressionAttributeValues[":from"]["S"]:
            raise self.exceptions.ConditionalCheckFailedException(key)
        assert UpdateExpression.startswith("SET "), UpdateExpression
        for part in UpdateExpression[4:].split(", "):
            name, value = part.split(" = ")
            held[ExpressionAttributeNames[name]] = ExpressionAttributeValues[value]

    def get_item(self, TableName, Key, ConsistentRead=False):
        assert TableName == "github-app-runner-budget" and ConsistentRead, (TableName, ConsistentRead)
        if Key["group"]["S"].startswith("waiting/"):
            item = self.waiting.get(Key["group"]["S"])
            return {"Item": dict(item)} if item else {}
        if Key["group"]["S"] == "switch/open-jobs":
            return {"Item": dict(self.switch)} if self.switch else {}
        if Key["group"]["S"].startswith(("scan/", "pools/", "queue/", "quiet/", "runs/", "mac/")):
            item = self.state.get(Key["group"]["S"])
            return {"Item": json.loads(json.dumps(item))} if item else {}
        self.bucket_reads.append(Key["group"]["S"])
        item = self.buckets.get(Key["group"]["S"])
        return {"Item": json.loads(json.dumps(item))} if item else {}

    def put_item(self, TableName, Item, ConditionExpression=None, ExpressionAttributeValues=None, ExpressionAttributeNames=None):
        if TableName == "github-app-runner-reruns":
            return self.put_rerun(Item, ConditionExpression, ExpressionAttributeValues, ExpressionAttributeNames)
        no_reserved(ConditionExpression)
        if TableName == "github-app-runner-budget":
            group = Item["group"]["S"]
            if group.startswith("waiting/"):
                assert ConditionExpression is None
                self.waiting[group] = dict(Item)
                return
            if group.startswith(("scan/", "pools/", "queue/", "quiet/", "runs/", "mac/")):
                assert ConditionExpression is None
                self.state[group] = json.loads(json.dumps(Item))
                return
            self.bucket_writes.append(Item)
            if self.conflicts:
                self.conflicts -= 1
                if self.rival:
                    self.buckets[group] = self.rival(self.buckets.get(group))
                raise self.exceptions.ConditionalCheckFailedException(group)
            held = self.buckets.get(group)
            if ConditionExpression == "attribute_not_exists(#g)":
                ok = held is None and ExpressionAttributeNames == {"#g": "group"}
            else:
                ok = (ConditionExpression == "#v = :v" and held is not None
                      and held["version"]["N"] == ExpressionAttributeValues[":v"]["N"])
            if not ok:
                raise self.exceptions.ConditionalCheckFailedException(group)
            self.buckets[group] = Item
            return
        if Item["repo"]["S"] == "__open__":
            key = ("__open__", Item["job"]["S"])
            held = self.items.get(key)
            if not self.holds(ConditionExpression, held):
                raise self.exceptions.ConditionalCheckFailedException(key)
            self.items[key] = json.loads(json.dumps(Item))
            return
        key, t = (Item["repo"]["S"], Item["job"]["S"]), int(ExpressionAttributeValues[":now"]["N"])
        held = self.items.get(key)
        if held is not None and int(held["expires_at"]["N"]) >= t:
            raise self.exceptions.ConditionalCheckFailedException(key)
        self.items[key] = Item

    def query(self, TableName, ConsistentRead, KeyConditionExpression, ExpressionAttributeValues, **kw):
        no_reserved(KeyConditionExpression, kw.get("FilterExpression"))
        repo = ExpressionAttributeValues[":repo"]["S"]
        if TableName == "github-app-runner-reruns":
            v, mine = ExpressionAttributeValues, [i for (r, _), i in self.reruns.items() if r == repo]
            assert ConsistentRead, kw
            if kw["FilterExpression"] == "#s IN (:pending, :spot)":
                keep = [i for i in mine if i["state"]["S"] in (v[":pending"]["S"], v[":spot"]["S"])]
            else:
                assert kw["FilterExpression"] == "run_id = :run AND #called = :yes", kw
                called = kw["ExpressionAttributeNames"]["#called"]
                keep = [i for i in mine if i["run_id"] == v[":run"] and i[called] == v[":yes"]]
            return {"Items": json.loads(json.dumps(keep))}
        self.queries.append(ConsistentRead)
        return {"Items": [item for (r, _), item in list(self.items.items()) if r == repo]}

    def delete_item(self, TableName, Key, ConditionExpression=None, ExpressionAttributeNames=None,
                    ExpressionAttributeValues=None):
        """Claims and decision locks are deleted only while they carry the deleter's nonce, as DynamoDB judges it."""
        if Key["repo"]["S"] == "__open__":
            key = ("__open__", Key["job"]["S"])
            if not self.holds(ConditionExpression, self.items.get(key)):
                raise self.exceptions.ConditionalCheckFailedException(key)
            self.items.pop(key, None)
            return
        no_reserved(ConditionExpression)
        assert ConditionExpression == "#n = :nonce" and ExpressionAttributeNames == {"#n": "nonce"}, ConditionExpression
        key = (Key["repo"]["S"], Key["job"]["S"])
        held = self.items.get(key)
        if held is None or held["nonce"]["S"] != ExpressionAttributeValues[":nonce"]["S"]:
            raise self.exceptions.ConditionalCheckFailedException(key)
        if key[0] == "__decide__":
            self.dropped_locks = getattr(self, "dropped_locks", []) + [key]
        else:
            self.deleted.append(key)
        self.items.pop(key)


class FakeCloudWatch:
    def __init__(self):
        self.metrics = []

    def put_metric_data(self, Namespace, MetricData):
        self.metrics.append((Namespace, MetricData))


class FakeSSM:
    class exceptions:
        ParameterNotFound = KeyError

    def __init__(self):
        self.put, self.deleted, self.fail_put = [], [], False

    def get_parameter(self, Name, WithDecryption=False):
        assert Name.startswith("/aws/service/canonical/"), Name
        return {"Parameter": {"Value": "ami-canonical"}}

    def put_parameter(self, **kw):
        if self.fail_put:
            raise RuntimeError("ssm down")
        self.put.append(kw)

    def delete_parameter(self, Name):
        self.deleted.append(Name)


class FakeSecrets:
    def __init__(self, values):
        self.values, self.read = values, []

    def get_secret_value(self, SecretId):
        self.read.append(SecretId)
        if SecretId not in self.values:
            raise Refused("ResourceNotFoundException")
        if self.values[SecretId] is PermissionError:
            raise Refused("AccessDeniedException")
        return {"SecretString": self.values[SecretId]}


class FakeGitHub:
    def __init__(self):
        self.calls, self.runs, self.jobs, self.runners, self.job_status = [], {}, {}, {}, {}
        self.created, self.job_details = {}, {}
        # run id -> {"status", "conclusion", "run_attempt"}; a rerun GitHub accepts starts the run's next attempt.
        self.run_info, self.reruns, self.rerun_refusal, self.rerun_lost = {}, [], None, False

    def __call__(self, method, path, pat, body=None):
        self.calls.append((method, path, pat))
        m = re.match(r"/repos/(.+?)/actions/jobs/(\d+)/rerun$", path)
        if m and method == "POST":
            if self.rerun_refusal:
                raise urllib.error.HTTPError(path, self.rerun_refusal, "refused", {}, io.BytesIO(b'{"message":"no"}'))
            job = int(m.group(2))
            run = next(r for r, info in self.run_info.items() if job in info.get("jobs", ()))
            info = self.run_info[run]
            info.update(status="queued", conclusion=None, run_attempt=info.get("run_attempt", 1) + 1,
                        jobs=tuple(j + 1000 if j == job else j for j in info["jobs"]))
            self.reruns.append((m.group(1), job, pat))
            if self.rerun_lost:
                raise TimeoutError("The read operation timed out")
            return {}
        m = re.match(r"/repos/(.+?)/actions/runs/(\d+)/jobs\?filter=latest&per_page=100&page=(\d+)$", path)
        if m and int(m.group(2)) in self.run_info:
            ids = self.run_info[int(m.group(2))]["jobs"]
            return {"jobs": [{"id": j} for j in ids][(int(m.group(3)) - 1) * 100:int(m.group(3)) * 100]}
        m = re.match(r"/repos/(.+?)/actions/runs/(\d+)$", path)
        if m:
            info = self.run_info[int(m.group(2))]
            return {"id": int(m.group(2)), "status": info["status"], "conclusion": info.get("conclusion"),
                    "run_attempt": info.get("run_attempt", 1)}
        if path.endswith("/actions/runners/registration-token"):
            return {"token": "REGTOKEN", "expires_at": "2026-09-27T17:00:00Z"}
        m = re.match(r"/repos/(.+?)/actions/runs\?status=(\w+)", path)
        if m:
            runs = self.runs.get((m.group(1), m.group(2)), [])
            return {"total_count": len(runs), "workflow_runs": [{"id": r} for r in runs]}
        m = re.match(r"/repos/(.+?)/actions/jobs/(\d+)$", path)
        if m and isinstance(self.job_status.get(int(m.group(2))), int):   # an HTTP error status for this job
            raise urllib.error.HTTPError(path, self.job_status[int(m.group(2))], "error", {}, None)
        if m:
            return {"id": int(m.group(2)), "status": self.job_status.get(int(m.group(2)), "queued"),
                    "created_at": self.created.get(int(m.group(2)), NOW.isoformat()), **self.job_details.get(int(m.group(2)), {})}
        m = re.match(r"/repos/(.+?)/actions/runs/(\d+)/jobs", path)
        if m:
            return {"jobs": self.jobs.get(int(m.group(2)), [])}
        m = re.match(r"/repos/(.+?)/actions/runners\?(?:name=([^&]+))?", path)
        if m:
            runners = list(self.runners.get(m.group(1), {}).values())
            if m.group(2):
                runners = [r for r in runners if r.get("name") == m.group(2)]
            return {"runners": runners}
        return {}


class Hooked:
    """A fake client behind botocore's before-call event: every public method fires the
    registered handlers first, as a real client does for every operation."""
    def __init__(self, fake):
        hooks = []
        object.__setattr__(self, "_fake", fake)
        object.__setattr__(self, "_hooks", hooks)
        object.__setattr__(self, "meta", types.SimpleNamespace(
            events=types.SimpleNamespace(register=lambda event, fn: hooks.append(fn))))

    def __getattr__(self, name):
        attr = getattr(self._fake, name)
        if name.startswith("_") or isinstance(attr, type) or not callable(attr):
            return attr
        def call(*args, **kwargs):
            for hook in self._hooks:
                hook(event_name=f"before-call.{name}")
            return attr(*args, **kwargs)
        return call

    def __setattr__(self, name, value):
        setattr(self._fake, name, value)


def load_app(tokens=None):
    ec2, ssm, dynamo, cw = FakeEC2(), FakeSSM(), FakeDynamo(), FakeCloudWatch()
    secrets = FakeSecrets(tokens if tokens is not None else {
        f"github-runner/repo-pat/{COLTON}": "PAT-COLTON", f"github-runner/repo-pat/{DOLPHIN}": "PAT-DOLPHIN",
        f"github-runner/repo-pat/{IMAGINE}": "PAT-IMAGINE"})
    fake_boto3 = types.ModuleType("boto3")
    configs, invoked = [], FakeLambda()
    def client(name, region_name=None, config=None):
        configs.append((name, config))
        if name == "ec2" and config is not None and config.retries.get("total_max_attempts") == 1:
            ec2.launch_config = config
        return Hooked({"ec2": ec2, "ssm": ssm, "secretsmanager": secrets, "dynamodb": dynamo, "cloudwatch": cw,
                       "lambda": invoked}[name])
    fake_boto3.client = client
    sys.modules["boto3"] = fake_boto3
    fake_botocore, fake_config = types.ModuleType("botocore"), types.ModuleType("botocore.config")
    fake_config.Config = lambda **kw: types.SimpleNamespace(**kw)
    fake_botocore.config = fake_config
    sys.modules["botocore"], sys.modules["botocore.config"] = fake_botocore, fake_config
    for k, v in ENV.items():
        __import__("os").environ[k] = v
    spec = importlib.util.spec_from_file_location("app_runner_under_test", APP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.real_github, mod.github = mod.github, FakeGitHub()
    mod.now = lambda: NOW
    mod.fake_dynamo, mod.fake_cloudwatch, mod.client_configs, mod.fake_lambda = dynamo, cw, configs, invoked
    return mod, ec2, ssm, secrets


def instance(iid, repo, job, age_min, size="xl"):
    return {"InstanceId": iid, "LaunchTime": NOW - timedelta(minutes=age_min), "State": {"Name": "running"},
            "Tags": [{"Key": "Role", "Value": "github-app-runner"}, {"Key": "Repo", "Value": repo},
                     {"Key": "JobId", "Value": job}, {"Key": "Size", "Value": size}]}


class RoutingTests(unittest.TestCase):
    def test_a_job_is_ours_only_if_every_label_is_one_our_runners_carry(self):
        app, *_ = load_app()
        cfg = REPOS[COLTON]
        self.assertEqual(app.job_size(cfg, ["self-hosted", "cc-games", "xl"]), "xl")
        self.assertEqual(app.job_size(cfg, ["Self-Hosted", "Linux", "X64", "CC-GAMES", "s"]), "s")
        for labels in (["self-hosted", "ARM64"], ["self-hosted", "cc-games"], ["self-hosted", "cc-games", "xl", "l"],
                       ["self-hosted", "cc-games", "xl", "gpu"], ["self-hosted", "dolphin", "xl"], ["ubuntu-latest"]):
            self.assertIsNone(app.job_size(cfg, labels), labels)

    def test_each_repos_labels_select_only_its_own_config(self):
        # A job is offered to a repo's controller only if every label is that repo's. Imagine's labels never select
        # another repo's config and theirs never select Imagine's; fcvm's metal labels select none of them.
        app, *_ = load_app()
        for repo, cfg in REPOS.items():
            for other, other_cfg in REPOS.items():
                labels = ["self-hosted", other_cfg["label"], "l"]
                self.assertEqual(app.job_size(cfg, labels), "l" if other == repo else None, (repo, labels))
            for fcvm_labels in (["self-hosted", "ARM64"], ["self-hosted", "X64"], ["self-hosted", "Linux", "X64"],
                                ["self-hosted", "imagine", "ARM64", "l"], ["self-hosted", "imagine", "l", "dolphin"]):
                self.assertIsNone(app.job_size(cfg, fcvm_labels), (repo, fcvm_labels))
        self.assertEqual(app.job_size(REPOS[IMAGINE], ["self-hosted", "Linux", "X64", "imagine", "xl"]), "xl")


class MacPoolTests(unittest.TestCase):
    """#1270: the Mac pool's queue age by label set and its runners' state, from the scan and listing the controller
    already makes."""

    def test_the_scan_counts_queued_mac_jobs_by_label_set(self):
        app, *_ = load_app()
        app.github.runs[(DOLPHIN, "queued")] = [5]
        app.github.jobs[5] = [
            {"id": 51, "status": "queued", "labels": ["self-hosted", "macOS", "ios-pool", "ios-simulator"],
             "created_at": (NOW - timedelta(minutes=40)).isoformat()},
            {"id": 52, "status": "queued", "labels": ["self-hosted", "macOS", "ios-pool"],
             "created_at": (NOW - timedelta(minutes=5)).isoformat()},
            {"id": 53, "status": "queued", "labels": ["ubuntu-latest"], "created_at": NOW.isoformat()},
        ]
        app.MAC.update(queued={}, scanned=False, runners=None)
        with contextlib.redirect_stdout(io.StringIO()):
            app.queued_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT")
        self.assertTrue(app.MAC["scanned"])
        self.assertEqual(set(app.MAC["queued"]), {"ios-pool+ios-simulator", "ios-pool"})
        self.assertGreaterEqual(app.MAC["queued"]["ios-pool+ios-simulator"], 39 * 60)
        self.assertLess(app.MAC["queued"]["ios-pool"], 6 * 60)
        app.publish_counts([])
        _, data = app.fake_cloudwatch.metrics[-1]
        ages = {d["Dimensions"][0]["Value"]: d["Value"] for d in data if d["MetricName"] == "MacQueuedSeconds"}
        self.assertEqual(set(ages), {"ios-pool", "ios-pool+ios-simulator", "bare-metal+ios-pool"})
        self.assertEqual(ages["bare-metal+ios-pool"], 0, "a standard set with nothing waiting reads 0")

    def test_a_virtual_runners_job_is_counted_by_its_label_and_launches_nothing(self):
        # runner-keeper.tf: its keeper serves it; the alarm runner-keeper-queue reads this figure.
        app, ec2, *_ = load_app()
        app.github.runs[(DOLPHIN, "queued")] = [6]
        app.github.jobs[6] = [
            {"id": 61, "status": "queued", "labels": ["self-hosted", "Linux", "ARM64", "Dolphin-Virtual"],
             "created_at": (NOW - timedelta(minutes=12)).isoformat()}]
        app.MAC.update(queued={}, scanned=False, runners=None)
        with contextlib.redirect_stdout(io.StringIO()):
            ours = app.queued_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT")
        self.assertEqual(list(app.MAC["queued"]), ["dolphin-virtual"])
        self.assertEqual(app.MAC["queued"]["dolphin-virtual"], 12 * 60)
        self.assertFalse(ours)
        self.assertEqual(ec2.launched, [])

    def test_a_scan_that_fails_publishes_no_mac_age(self):
        # Codex on #1276: a failed listing must not make an unread Mac queue read 0.
        app, *_ = load_app()
        app.MAC.update(queued={}, scanned=False, runners=None)
        fake = app.github
        def failing(method, path, pat, body=None):
            if "/actions/runs?status=" in path:
                raise TimeoutError("GitHub")
            return fake(method, path, pat, body)
        app.github = failing
        with self.assertRaises(TimeoutError), contextlib.redirect_stdout(io.StringIO()):
            app.queued_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT")
        self.assertFalse(app.MAC["scanned"])
        app.publish_counts([])
        names = {d["MetricName"] for _, data in app.fake_cloudwatch.metrics for d in data}
        self.assertNotIn("MacQueuedSeconds", names)

    def test_another_owners_scan_publishes_no_mac_age(self):
        app, *_ = load_app()
        app.MAC.update(queued={}, scanned=False, runners=None)
        with contextlib.redirect_stdout(io.StringIO()):
            app.queued_jobs(COLTON, app.config()[0][COLTON], "PAT")
        self.assertFalse(app.MAC["scanned"])
        app.publish_counts([])
        names = {d["MetricName"] for _, data in app.fake_cloudwatch.metrics for d in data}
        self.assertNotIn("MacQueuedSeconds", names)

    def test_label_sets_are_bounded(self):
        app, *_ = load_app()
        app.MAC.update(queued={}, scanned=True, runners=None)
        for n in range(app.MAC_MAX_LABEL_SETS + 5):
            app.note_mac_job({"labels": ["macOS", f"odd-{n}"], "created_at": NOW.isoformat()})
        self.assertEqual(len(app.MAC["queued"]), app.MAC_MAX_LABEL_SETS + 1)
        self.assertIn("other", app.MAC["queued"])

    def test_the_mac_runners_are_listed_once_and_published(self):
        app, *_ = load_app()
        app.MAC.update(queued={}, scanned=False, runners=None)
        runners = {
            "air-ci-1": {"status": "offline", "busy": False, "labels": [{"name": "macOS"}, {"name": "ios-pool"}]},
            "mini-4": {"status": "online", "busy": True, "labels": [{"name": "macOS"}, {"name": "ios-pool"}]},
            "i-0abc": {"status": "online", "busy": True, "labels": [{"name": "dolphin"}, {"name": "l"}]},
        }
        with mock.patch.object(app, "list_runners", return_value=(runners, True)) as listing:
            self.assertEqual(app.mac_runner_state("TOKEN"), [("air-ci-1", False, False), ("mini-4", True, True)])
            app.mac_runner_state("TOKEN")
        self.assertEqual(listing.call_count, 1, "once a round")
        self.assertEqual(listing.call_args.kwargs["path"], app.ORG_RUNNERS_PATH)
        app.publish_counts([])
        _, data = app.fake_cloudwatch.metrics[-1]
        got = {(d["MetricName"], d["Dimensions"][0]["Value"]): d["Value"] for d in data if d["MetricName"].startswith("MacRunner")}
        self.assertEqual(got, {("MacRunnerOnline", "air-ci-1"): 0, ("MacRunnerBusy", "air-ci-1"): 0,
                               ("MacRunnerOnline", "mini-4"): 1, ("MacRunnerBusy", "mini-4"): 1,
                               ("MacRunners", "busy"): 1, ("MacRunners", "offline"): 1, ("MacRunners", "online"): 1})

    def test_mac_runner_offline_and_busy_drops_publish_transitions_only(self):
        app, *_ = load_app()
        # Round 1: seed initial state — no drop metrics emitted.
        app.MAC.update(queued={}, scanned=False, runners=[
            ("macrun-unit-06", True, False),
            ("macrun-unit-17", True, True),
            ("air-1", False, False),
        ])
        app.publish_counts([])
        _, data1 = app.fake_cloudwatch.metrics[-1]
        self.assertFalse(any(d["MetricName"].endswith("Drop") for d in data1))

        # Round 2: unit-06 drops while idle, unit-17 drops mid-job (busy), air-1 stays offline.
        app.MAC.update(queued={}, scanned=False, runners=[
            ("macrun-unit-06", False, False),
            ("macrun-unit-17", False, False),
            ("air-1", False, False),
        ])
        with contextlib.redirect_stdout(io.StringIO()):
            app.publish_counts([])
        _, data2 = app.fake_cloudwatch.metrics[-1]
        drops2 = {(d["MetricName"], d["Dimensions"][0]["Value"]): d["Value"]
                  for d in data2 if d["MetricName"].endswith("Drop")}
        self.assertEqual(drops2, {
            ("MacRunnerOfflineDrop", "macrun-unit-06"): 1,
            ("MacRunnerOfflineDrop", "macrun-unit-17"): 1,
            ("MacRunnerBusyDrop", "macrun-unit-17"): 1,
        })

        # Round 3: still offline -> no duplicate drop metrics.
        app.MAC.update(queued={}, scanned=False, runners=[
            ("macrun-unit-06", False, False),
            ("macrun-unit-17", False, False),
            ("air-1", False, False),
        ])
        app.publish_counts([])
        _, data3 = app.fake_cloudwatch.metrics[-1]
        self.assertFalse(any(d["MetricName"].endswith("Drop") for d in data3))

        # Round 4 -> 5: unit-17 recovers online+busy, then drops again -> second drop emitted.
        app.MAC.update(queued={}, scanned=False, runners=[("macrun-unit-17", True, True)])
        app.publish_counts([])
        app.MAC.update(queued={}, scanned=False, runners=[("macrun-unit-17", False, False)])
        with contextlib.redirect_stdout(io.StringIO()):
            app.publish_counts([])
        _, data5 = app.fake_cloudwatch.metrics[-1]
        drops5 = {(d["MetricName"], d["Dimensions"][0]["Value"]): d["Value"]
                  for d in data5 if d["MetricName"].endswith("Drop")}
        self.assertEqual(drops5, {
            ("MacRunnerOfflineDrop", "macrun-unit-17"): 1,
            ("MacRunnerBusyDrop", "macrun-unit-17"): 1,
        })

    def test_mac_runner_drop_state_errors_and_cloudwatch_retry(self):
        app, *_ = load_app()
        t0 = NOW
        t1 = NOW + timedelta(minutes=16)
        # Seed online+busy state at t0.
        app.MAC.update(queued={}, scanned=False, runners=[("macrun-unit-17", True, True)])
        with mock.patch.object(app, "now", return_value=t0):
            app.publish_counts([])
        # Runner drops at t0, CloudWatch put_metric_data fails: drop must stay in pending outbox.
        app.MAC.update(queued={}, scanned=False, runners=[("macrun-unit-17", False, False)])
        with mock.patch.object(app, "now", return_value=t0), \
             mock.patch.object(app.fake_cloudwatch, "put_metric_data", side_effect=RuntimeError("cw down")), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                app.publish_counts([])
        # Runner recovers online BEFORE next round at t1 (16m later): pending drop must STILL publish
        # with the original t0 Timestamp so it is neither lost on recovery nor placed in a later window.
        app.MAC.update(queued={}, scanned=False, runners=[("macrun-unit-17", True, False)])
        orig_put = app.fake_dynamo.put_item
        puts = []

        def fail_second_put(*a, **kw):
            puts.append(1)
            if len(puts) == 2:
                raise RuntimeError("ddb clear failed")
            return orig_put(*a, **kw)

        with mock.patch.object(app, "now", return_value=t1), \
             mock.patch.object(app.fake_dynamo, "put_item", side_effect=fail_second_put), \
             contextlib.redirect_stdout(io.StringIO()):
            app.publish_counts([])
        _, data = app.fake_cloudwatch.metrics[-1]
        drop_points = [(d["MetricName"], d["Dimensions"][0]["Value"], d["Timestamp"])
                       for d in data if d["MetricName"].endswith("Drop")]
        self.assertEqual(drop_points, [
            ("MacRunnerOfflineDrop", "macrun-unit-17", t0),
            ("MacRunnerBusyDrop", "macrun-unit-17", t0),
        ])
        # Because clear_mac_runner_pending failed above, the next round retries with the SAME t0 Timestamp
        # (same 15-min window, never creating a second breaching window) and then clears pending.
        with mock.patch.object(app, "now", return_value=t1 + timedelta(minutes=2)):
            app.publish_counts([])
        _, data_retry = app.fake_cloudwatch.metrics[-1]
        retry_points = [(d["MetricName"], d["Dimensions"][0]["Value"], d["Timestamp"])
                        for d in data_retry if d["MetricName"].endswith("Drop")]
        self.assertEqual(retry_points, drop_points)
        self.assertEqual(json.loads(app.fake_dynamo.state[app.MAC_STATE_KEY]["state"]["S"])["pending"], [])

        # Corrupted JSON in mac/runners self-heals by re-seeding without crashing or emitting false drops.
        app.fake_dynamo.state[app.MAC_STATE_KEY] = {"group": {"S": app.MAC_STATE_KEY}, "state": {"S": "{bad"}}
        app.MAC.update(queued={}, scanned=False, runners=[("macrun-unit-17", True, False)])
        with contextlib.redirect_stdout(io.StringIO()):
            app.publish_counts([])
        self.assertEqual(json.loads(app.fake_dynamo.state[app.MAC_STATE_KEY]["state"]["S"]),
                         {"runners": {"macrun-unit-17": [True, False]}, "pending": []})
        # Simulate get_item failure: publish_counts still publishes MacRunnerOnline cleanly.
        with mock.patch.object(app.fake_dynamo, "get_item", side_effect=RuntimeError("ddb down")), \
             contextlib.redirect_stdout(io.StringIO()):
            app.publish_counts([])
        _, data2 = app.fake_cloudwatch.metrics[-1]
        self.assertFalse(any(d["MetricName"].endswith("Drop") for d in data2))
        self.assertTrue(any(d["MetricName"] == "MacRunnerOnline" for d in data2))

    def test_a_failed_or_partial_listing_publishes_no_runner_state(self):
        for side_effect in (RuntimeError("down"), None):
            app, *_ = load_app()
            app.MAC.update(queued={}, scanned=False, runners=None)
            kw = {"side_effect": side_effect} if side_effect else {"return_value": ({}, False)}
            with mock.patch.object(app, "list_runners", **kw), contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(app.mac_runner_state("TOKEN"))

    def test_dev_boxes_may_read_metrics(self):
        status = (ROOT / "applied-status.tf").read_text()
        self.assertIn('Action   = ["cloudwatch:GetMetricData", "cloudwatch:GetMetricStatistics", "cloudwatch:ListMetrics"]',
                      status)
        # Not in the shared statements: dev-server-role's inline policy is at IAM's size limit.
        shared = status.split("dev_box_deploy_status_statements = concat(")[1].split("\n  ])")[0]
        self.assertNotIn("ReadMetrics", shared)
        self.assertIn("local.dev_box_deploy_status_statements, [local.dev_box_read_metrics_statement])",
                      (ROOT / "nextjs-dev.tf").read_text())
        self.assertIn("}, local.dev_box_read_metrics_statement,", (ROOT / "constellation-account.tf").read_text())


class LaunchTests(unittest.TestCase):
    def deliver(self, app, repo=COLTON, labels=("self-hosted", "cc-games", "xl"), job=7, action="queued"):
        return app.handler({"repo": repo, "action": action, "workflow_job": {"id": job, "labels": list(labels)}}, None)

    def test_a_queued_job_gets_one_host_from_its_size_pool_with_its_repos_token(self):
        app, ec2, ssm, secrets = load_app()
        result = self.deliver(app)
        self.assertEqual(result["outcome"], "launched")
        (kw,) = ec2.launched
        self.assertEqual(kw["InstanceType"], "c7a.16xlarge")
        self.assertEqual(kw["ImageId"], "ami-canonical")
        self.assertEqual(kw["InstanceInitiatedShutdownBehavior"], "terminate")
        self.assertEqual(kw["InstanceMarketOptions"]["MarketType"], "spot")
        self.assertEqual(kw["NetworkInterfaces"][0]["Groups"], ["sg-app"])
        tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}
        self.assertEqual((tags["Role"], tags["Repo"], tags["JobId"], tags["Size"]), ("github-app-runner", COLTON, "7", "xl"))
        self.assertIn(("POST", f"/repos/{COLTON}/actions/runners/registration-token", "PAT-COLTON"), app.github.calls)
        self.assertEqual(secrets.read, [f"github-runner/repo-pat/{COLTON}"])
        (put,) = ssm.put
        self.assertEqual(put["Name"], f"/github-runner/bootstrap/{ec2.instances[0]['InstanceId']}")
        self.assertIn({"Key": "InstanceArn", "Value": f"arn:aws:ec2:us-west-1:123456789012:instance/{ec2.instances[0]['InstanceId']}"}, put["Tags"])
        self.assertIn({"Key": "Fleet", "Value": "github-app-runner"}, put["Tags"])
        self.assertLessEqual(len(kw["UserData"]), 16 * 1024)
        script = launch_script(kw)
        self.assertIn(f"REPO='{COLTON}'", script)
        self.assertIn("LABELS='cc-games,xl'", script)
        self.assertNotIn("REGTOKEN", script, "the registration token must never be in user data")

    def test_an_imagine_job_gets_a_host_registered_to_imagine_alone(self):
        app, ec2, ssm, secrets = load_app()
        result = self.deliver(app, repo=IMAGINE, labels=("self-hosted", "imagine", "l"), job=11)
        self.assertEqual(result["outcome"], "launched")
        (kw,) = ec2.launched
        self.assertEqual(kw["InstanceType"], "c7a.8xlarge")
        tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}
        self.assertEqual((tags["Role"], tags["Repo"], tags["JobId"], tags["Size"]), ("github-app-runner", IMAGINE, "11", "l"))
        self.assertEqual(kw["IamInstanceProfile"], {"Name": "github-app-runner-profile"})
        # Its registration token is Imagine's, asked with Imagine's token, and nothing of any other repo is read.
        self.assertIn(("POST", f"/repos/{IMAGINE}/actions/runners/registration-token", "PAT-IMAGINE"), app.github.calls)
        self.assertEqual(secrets.read, [f"github-runner/repo-pat/{IMAGINE}"])
        self.assertFalse([c for c in app.github.calls if not c[1].startswith(f"/repos/{IMAGINE}/")], app.github.calls)
        script = launch_script(kw)
        self.assertIn(f"REPO='{IMAGINE}'", script)
        self.assertIn("LABELS='imagine,l'", script)
        self.assertNotIn("REGTOKEN", script)

    def test_dolphin_labs_hosts_have_their_own_profile_and_every_other_repos_the_shared_one(self):
        store = (ROOT / "dolphin-labs-ci-store.tf").read_text()
        own = re.search(r'resource "aws_iam_instance_profile" "runner_app_dolphin_labs" \{.*?name\s*= "([^"]+)"', store, re.S).group(1)
        self.assertEqual(re.search(r'dolphin_labs_ci_store_repo = "([^"]+)"', store).group(1), DOLPHIN)
        films = "dolphin-labs-hq/dolphin-films"
        cfg = {"label": "dolphin", "max": 3, "max_vcpus": None, "pat_secret": f"github-runner/repo-pat/{films}", "sizes": SIZES, "vcpus": VCPUS}
        app, ec2, *_ = load_app()
        self.assertEqual(set(app.REPO_PROFILES), {DOLPHIN})
        networks = [{"region": "us-west-1", "security_group_id": "sg-app", "subnets": SUBNETS}]
        for repo, want in ((DOLPHIN, own), (COLTON, ENV["INSTANCE_PROFILE"]), (IMAGINE, ENV["INSTANCE_PROFILE"]), (films, ENV["INSTANCE_PROFILE"])):
            before = len(ec2.launched)
            app.launch(repo, {**cfg}, networks, "s", "9", "TOKEN", f"nonce-{repo}")
            self.assertEqual([kw["IamInstanceProfile"] for kw in ec2.launched[before:]], [{"Name": want}], repo)

    def test_a_job_naming_another_repos_label_is_not_launched_for(self):
        app, ec2, *_ = load_app()
        for repo, labels in ((IMAGINE, ("self-hosted", "cc-games", "l")), (COLTON, ("self-hosted", "imagine", "l")),
                             (IMAGINE, ("self-hosted", "ARM64"))):
            self.assertEqual(self.deliver(app, repo=repo, labels=labels), {"ignored": "labels"}, (repo, labels))
        self.assertEqual(ec2.launched, [])

    def test_a_delivery_for_fcvm_reaching_the_app_runner_launches_nothing(self):
        app, ec2, *_ = load_app()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.deliver(app, repo=FCVM, labels=("self-hosted", "imagine", "l")), {"ignored": "repo"})
        self.assertEqual(ec2.launched, [])

    def test_imagines_cap_is_its_own(self):
        app, ec2, *_ = load_app()
        ec2.instances += [instance(f"i-{n}", IMAGINE, str(100 + n), 1) for n in range(3)]
        self.assertEqual(self.deliver(app, repo=IMAGINE, labels=("self-hosted", "imagine", "l"))["outcome"], "cap")
        self.assertEqual(self.deliver(app)["outcome"], "launched", "Imagine at its cap holds no other repo back")

    def test_a_redelivered_job_launches_nothing(self):
        app, ec2, *_ = load_app()
        ec2.instances.append(instance("i-existing", COLTON, "7", 1))
        self.assertEqual(self.deliver(app)["outcome"], "exists")
        self.assertEqual(ec2.launched, [])

    def test_a_repo_at_its_cap_waits(self):
        app, ec2, *_ = load_app()
        ec2.instances += [instance(f"i-{n}", COLTON, str(100 + n), 1) for n in range(3)]
        self.assertEqual(self.deliver(app)["outcome"], "cap")
        self.assertEqual(ec2.launched, [])

    def test_caps_are_per_repo(self):
        app, ec2, *_ = load_app()
        ec2.instances += [instance(f"i-{n}", DOLPHIN, str(100 + n), 1) for n in range(3)]
        self.assertEqual(self.deliver(app)["outcome"], "launched")

    def test_a_refused_pool_falls_through_to_the_next(self):
        app, ec2, *_ = load_app()
        ec2.refuse = {"c7a.16xlarge"}
        self.assertEqual(self.deliver(app)["outcome"], "launched")
        self.assertEqual(ec2.launched[0]["InstanceType"], "c7i.16xlarge")

    def test_an_ambiguous_launch_error_tries_no_other_pool(self):
        # EC2 may have created an instance behind a timeout; another pool could be a duplicate.
        app, ec2, *_ = load_app()
        ec2.ambiguous = True
        self.assertNotEqual(self.deliver(app)["outcome"], "launched")
        self.assertEqual(len(ec2.attempts), 1, "an ambiguous error must not fall through to another pool")

    def test_every_launch_attempt_carries_its_own_client_token(self):
        app, ec2, *_ = load_app()
        ec2.refuse = {"c7a.16xlarge"}
        self.deliver(app)
        tokens = [kw.get("ClientToken") for kw in ec2.attempts]
        self.assertTrue(all(tokens), "RunInstances without a ClientToken is not idempotent under SDK retries")
        self.assertEqual(len(set(tokens)), len(tokens))

    def test_a_redelivery_before_the_host_is_listed_launches_nothing(self):
        # DescribeInstances is eventually consistent: hide the first host from the listing and
        # redeliver. The strongly consistent claim must still stop a second launch.
        app, ec2, *_ = load_app()
        self.assertEqual(self.deliver(app)["outcome"], "launched")
        ec2.instances.clear()
        self.assertEqual(self.deliver(app)["outcome"], "claimed")
        self.assertEqual(len(ec2.launched), 1)

    def test_a_definite_failure_releases_the_claim_and_an_ambiguous_one_keeps_it(self):
        app, ec2, *_ = load_app()
        ec2.refuse = {t for size in SIZES.values() for t in size}
        self.assertEqual(self.deliver(app)["outcome"], "failed")
        self.assertEqual(len(app.fake_dynamo.deleted), 1, "every pool refused: the claim must go so the job retries")
        ec2.refuse = set()
        ec2.ambiguous = True
        self.assertEqual(self.deliver(app)["outcome"], "failed")
        self.assertEqual(len(app.fake_dynamo.deleted), 1, "an ambiguous error may have launched: keep the claim")
        ec2.ambiguous = False
        self.assertEqual(self.deliver(app)["outcome"], "claimed")

    def test_every_aws_client_has_bounded_timeouts(self):
        app, *_ = load_app()
        self.assertEqual(len(app.client_configs), 7)
        for name, config in app.client_configs:
            self.assertIsNotNone(config, f"{name}: botocore's default 60 s reads can eat the publishing reserve")
            self.assertLessEqual(config.connect_timeout, 5, name)
            self.assertLessEqual(config.read_timeout, 20, name)
            self.assertLessEqual(config.retries["total_max_attempts"], 2, name)

    def test_a_repo_whose_share_is_already_spent_starts_no_call(self):
        app, ec2, *_ = load_app()
        app.DEADLINE[0] = 0
        read = []
        app.repo_pat = lambda cfg: read.append(cfg) or "PAT"
        self.assertEqual(app.reconcile(DOLPHIN, REPOS[DOLPHIN], []), {"repo": DOLPHIN, "skipped": "no time left"})
        self.assertEqual(read, [])
        self.assertEqual(app.github.calls, [])

    def test_pool_probing_stops_at_the_deadline_and_frees_the_job(self):
        app, ec2, *_ = load_app()
        ec2.refuse = {t for size in SIZES.values() for t in size}
        real = ec2.run_instances
        def slow(**kw):
            app.DEADLINE[0] = 0   # this refusal came back after the repo's share ended
            return real(**kw)
        ec2.run_instances = slow
        self.assertEqual(self.deliver(app)["outcome"], "failed")
        self.assertEqual(len(ec2.attempts), 1, "no pool may be tried after the deadline")
        self.assertEqual(len(app.fake_dynamo.deleted), 1, "nothing launched: the job must not wait out its claim")

    def test_no_launch_attempt_starts_without_time_for_one_to_finish(self):
        app, ec2, *_ = load_app()
        app.DEADLINE[0] = time.monotonic() + app.LAUNCH_ATTEMPT_SECONDS - 3
        outcome, _ = app.ensure_runner(COLTON, REPOS[COLTON], app.config()[1], "PAT", "7", "xl", [])
        self.assertEqual(outcome, "failed")
        self.assertEqual(getattr(ec2, "attempts", []), [])
        self.assertEqual(len(app.fake_dynamo.deleted), 1, "nothing launched: the claim goes")

    def test_the_reserve_outlasts_a_launch_handoff(self):
        app, *_ = load_app()
        # A failed handoff past the deadline (credential write, terminate, claim release) plus publishing.
        self.assertGreaterEqual(app.RESERVE_SECONDS, 4 * (3 + 8), "a failed handoff after the last attempt must fit")

    def test_a_failed_handoff_past_the_deadline_terminates_but_skips_the_tidy_up(self):
        app, ec2, ssm, _ = load_app()
        ssm.fail_put = True
        app.DEADLINE[0] = time.monotonic() + 100
        real = ec2.run_instances
        def accepted_late(**kw):
            out = real(**kw)
            app.DEADLINE[0] = 0
            return out
        ec2.run_instances = accepted_late
        outcome, _ = app.ensure_runner(COLTON, REPOS[COLTON], app.config()[1], "PAT", "7", "xl", [])
        self.assertEqual(outcome, "failed")
        self.assertEqual(ec2.terminated, [ec2.instances[0]["InstanceId"]])
        self.assertEqual(ssm.deleted, [], "the parameter tidy-up must not run past the deadline")

    def test_a_subnet_out_of_addresses_falls_through_to_the_next_pool(self):
        app, ec2, *_ = load_app()
        calls = []
        real = ec2.run_instances
        def full_first_subnet(**kw):
            calls.append(kw["NetworkInterfaces"][0]["SubnetId"])
            if len(calls) == 1:
                raise Refused("InsufficientFreeAddressesInSubnet")
            return real(**kw)
        ec2.run_instances = full_first_subnet
        self.assertEqual(self.deliver(app)["outcome"], "launched")

    def test_launches_use_a_client_with_sdk_retries_off(self):
        # A retried InsufficientInstanceCapacity cost 7-15 s per pool on the metal controller.
        app, ec2, *_ = load_app()
        self.assertEqual(ec2.launch_config.retries, {"total_max_attempts": 1})

    def test_a_failure_before_any_launch_request_releases_the_claim(self):
        app, ec2, *_ = load_app()
        real = app.registration_token
        app.registration_token = lambda repo, pat: (_ for _ in ()).throw(RuntimeError("GitHub 503"))
        with self.assertRaises(RuntimeError):
            self.deliver(app)
        self.assertEqual(ec2.launched, [])
        self.assertEqual(len(app.fake_dynamo.deleted), 1, "nothing launched: the job must not wait out the claim")
        app.registration_token = real
        self.assertEqual(self.deliver(app)["outcome"], "launched")

    def test_an_unreadable_token_fails_loudly_but_a_missing_one_skips(self):
        app, *_ = load_app(tokens={f"github-runner/repo-pat/{DOLPHIN}": PermissionError})
        self.assertIsNone(app.repo_pat(REPOS[COLTON]), "no value yet is the expected bootstrap state")
        with self.assertRaises(Refused):
            app.repo_pat(REPOS[DOLPHIN])

    def test_the_cap_holds_in_a_burst_the_listing_has_not_caught_up_with(self):
        # Distinct jobs, each redelivered after the listing "lost" the previous launches: the
        # consistent claims still count them against the repo's cap (3 for dolphin here).
        app, ec2, *_ = load_app()
        outcomes = []
        for job in range(1, 6):
            outcomes.append(self.deliver(app, repo=DOLPHIN, labels=("self-hosted", "dolphin", "l"), job=job)["outcome"])
            ec2.instances.clear()
        self.assertEqual(outcomes, ["launched"] * 3 + ["cap"] * 2)
        self.assertTrue(all(app.fake_dynamo.queries), "the cap must be counted with a consistent read")

    def test_a_definite_launch_refusal_is_raised_and_frees_the_job(self):
        app, ec2, *_ = load_app()
        ec2.refuse_code = "UnauthorizedOperation"
        with self.assertRaises(app.LaunchRefused):
            self.deliver(app)
        self.assertEqual(len(app.fake_dynamo.deleted), 1)
        self.assertEqual(len(ec2.attempts), 1, "a definite refusal must not be tried on every other pool")

    def test_a_spot_quota_refusal_is_counted_and_published_once_at_the_end(self):
        # #1250: the region's spot quota refused the Dolphin pool's launches and only the error alarm said so.
        app, ec2, *_ = load_app()
        ec2.refuse_code = "MaxSpotInstanceCountExceeded"
        with self.assertRaises(app.LaunchRefused):
            self.deliver(app)
        refusals = [d for _, data in app.fake_cloudwatch.metrics for d in data if d["MetricName"] == "LaunchRefusals"]
        self.assertEqual(refusals, [{"MetricName": "LaunchRefusals", "Dimensions": [{"Name": "Reason", "Value": "spot-quota"}],
                                     "Value": 1, "Unit": "Count"}])
        self.assertEqual(app.REFUSALS, {}, "the count is cleared once published")

    def test_no_refusal_publishes_no_refusal_metric(self):
        app, ec2, *_ = load_app()
        ec2.refuse_code = "UnauthorizedOperation"
        with self.assertRaises(app.LaunchRefused):
            self.deliver(app)
        self.assertFalse([d for _, data in app.fake_cloudwatch.metrics for d in data if d["MetricName"] == "LaunchRefusals"])

    def test_a_lost_refusal_count_does_not_fail_the_invocation(self):
        app, *_ = load_app()
        app.count_refusal("spot-quota")
        with mock.patch.object(app.fake_cloudwatch, "put_metric_data", side_effect=RuntimeError("down")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            app.flush_refusals()
        self.assertIn("not published", out.getvalue())

    def test_throttling_is_ambiguous_and_keeps_the_claim(self):
        app, ec2, *_ = load_app()
        ec2.refuse_code = "RequestLimitExceeded"
        self.assertEqual(self.deliver(app)["outcome"], "failed")
        self.assertEqual(app.fake_dynamo.deleted, [])

    def test_a_finished_host_frees_its_cap_slot_at_once(self):
        # Three short jobs launched and finished (listed as terminated) inside the claim window:
        # their claims must not keep the repo "full".
        app, ec2, *_ = load_app()
        launched = []
        for job in (1, 2, 3):
            # The listing has not caught up with any of them yet, so all three claims stand.
            self.assertEqual(self.deliver(app, repo=DOLPHIN, labels=("self-hosted", "dolphin", "l"), job=job)["outcome"], "launched")
            launched += ec2.instances
            ec2.instances = []
        self.assertEqual(len(app.fake_dynamo.items), 3)
        # Then they show up, already finished and terminated (a short job).
        for i in launched:
            i["State"]["Name"] = "terminated"
        ec2.instances = launched
        self.assertEqual(self.deliver(app, repo=DOLPHIN, labels=("self-hosted", "dolphin", "l"), job=4)["outcome"], "launched",
                         "finished hosts' claims kept the repo at its cap")
        self.assertEqual(len(app.fake_dynamo.deleted), 3, "listed launches release their claims")

    def test_a_failed_cleanup_after_launch_keeps_the_claim(self):
        app, ec2, ssm, _ = load_app()
        ssm.fail_put = True
        ec2.terminate_instances = lambda InstanceIds: (_ for _ in ()).throw(TimeoutError("terminate timed out"))
        self.assertEqual(self.deliver(app)["outcome"], "failed")
        self.assertEqual(app.fake_dynamo.deleted, [], "the host may be alive: releasing would allow a duplicate")

    def test_the_queue_scan_reads_every_page(self):
        app, *_ = load_app()
        pages_seen = []
        def github(method, path, pat, body=None):
            pages_seen.append(path)
            page = int(path.rsplit("page=", 1)[1])
            if "/jobs" in path:
                return {"jobs": [{"id": int(path.split("/runs/")[1].split("/")[0]) * 1000 + page,
                                  "status": "queued", "labels": ["self-hosted", "dolphin", "l"]}]}
            # Newest first, as GitHub lists them: pages 1-2 are 200 newer runs, page 3 the oldest.
            if "status=queued" in path and page <= 2:
                return {"total_count": 201, "workflow_runs": [{"id": page * 100 + n, "created_at": f"2026-09-27T1{page}:00:{n:02d}Z"}
                                                              for n in range(100)]}
            if "status=queued" in path:
                return {"total_count": 201, "workflow_runs": [{"id": 999, "created_at": "2026-09-27T09:00:00Z"}]}
            return {"total_count": 0, "workflow_runs": []}
        app.github = github
        jobs = app.queued_jobs(DOLPHIN, REPOS[DOLPHIN], "PAT")
        self.assertIn("999001", [j for j, _ in jobs], "the oldest run, on page 3, was never inspected")
        jobs_calls = [p for p in pages_seen if "/jobs" in p]
        self.assertIn("/runs/999/", jobs_calls[0], "the oldest run must be inspected first")

    def test_a_slow_run_listing_still_reaches_the_oldest_runs_jobs(self):
        # 1,000 queued runs and a GitHub that takes 10 s per run page: listing every page first
        # would use the whole 50 s scan before reading a single job.
        app, *_ = load_app()
        clock = [0.0]
        app.time = types.SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 0)
        app.DEADLINE[0] = 50
        def github(method, path, pat, body=None):
            page = int(path.rsplit("page=", 1)[1])
            if "/jobs" in path:
                run = int(path.split("/runs/")[1].split("/")[0])
                return {"jobs": [{"id": run, "status": "queued", "labels": ["self-hosted", "dolphin", "l"]}]}
            if "status=queued" not in path:
                return {"total_count": 0, "workflow_runs": []}
            clock[0] += 10
            return {"total_count": 1000, "workflow_runs": [
                {"id": (10 - page) * 100 + n, "created_at": f"2026-09-{27 - page:02d}T00:00:{n:02d}Z"} for n in range(100)]}
        app.github = github
        jobs = [int(j) for j, _ in app.queued_jobs(DOLPHIN, REPOS[DOLPHIN], "PAT")]
        self.assertIn(0, jobs, "the oldest run (last page) must be reached")
        self.assertEqual(jobs[:3], [0, 1, 2], "oldest first")

    def test_a_merge_queue_batch_job_is_launched_for_ahead_of_older_jobs(self):
        # dolphin-labs' batch jobs ask for `lq`: found after three older `l` runs, they still come first,
        # each class oldest first, so at the cap the next free host goes to the batch.
        app, *_ = load_app()
        def github(method, path, pat, body=None):
            if "/jobs" in path:
                run = int(path.split("/runs/")[1].split("/")[0])
                size = "lq" if run >= 10 else "l"
                return {"jobs": [{"id": run, "status": "queued", "labels": ["self-hosted", "dolphin", size]}]}
            if "status=queued" not in path:
                return {"total_count": 0, "workflow_runs": []}
            return {"total_count": 5, "workflow_runs": [
                {"id": run, "created_at": f"2026-11-27T1{n}:00:00Z"} for n, run in enumerate([1, 2, 3, 10, 11])]}
        app.github = github
        jobs = app.queued_jobs(DOLPHIN, REPOS[DOLPHIN], "PAT")
        self.assertEqual(jobs, [("10", "lq"), ("11", "lq"), ("1", "l"), ("2", "l"), ("3", "l")])

    def test_a_priority_release_or_validation_job_goes_ahead_of_a_batch(self):
        # dolphin-labs' refresh validations and production releases ask for `lp`: ahead of `lq` batch jobs,
        # older ones included, and of everything else; each class oldest first.
        app, *_ = load_app()
        sizes = {1: "l", 2: "lq", 3: "lp", 4: "lq", 5: "lp"}
        def github(method, path, pat, body=None):
            if "/jobs" in path:
                run = int(path.split("/runs/")[1].split("/")[0])
                return {"jobs": [{"id": run, "status": "queued", "labels": ["self-hosted", "dolphin", sizes[run]]}]}
            if "status=queued" not in path:
                return {"total_count": 0, "workflow_runs": []}
            return {"total_count": 5, "workflow_runs": [
                {"id": run, "created_at": f"2026-11-29T1{run}:00:00Z"} for run in sizes]}
        app.github = github
        jobs = app.queued_jobs(DOLPHIN, REPOS[DOLPHIN], "PAT")
        self.assertEqual(jobs, [("3", "lp"), ("5", "lp"), ("2", "lq"), ("4", "lq"), ("1", "l")])
        self.assertEqual(app.job_size(REPOS[DOLPHIN], ["self-hosted", "dolphin", "lp"]), "lp")
        # And only a priority size moves: without one, oldest first as before.
        self.assertEqual(app.job_size(REPOS[DOLPHIN], ["self-hosted", "dolphin", "lq"]), "lq")
        self.assertIsNone(app.job_size(REPOS[DOLPHIN], ["self-hosted", "dolphin", "l", "lq"]),
                          "a job asking for two sizes is no one's")

    def test_the_small_landing_lane_is_s_hosts_launched_in_lqs_turn(self):
        # `sq` (dolphin-labs #5569): the landing lane's light jobs on `s` hosts. Every repo with `s` gets it from
        # config(), with `s`'s types and vCPUs, in a map of its own (REPO_SHARED's is one object for every repo).
        app, *_ = load_app()
        shared = {"sizes": {**SIZES, "s": ["c7a.2xlarge", "c7i.2xlarge"]}, "vcpus": VCPUS}
        bare = {repo: {k: v for k, v in cfg.items() if k not in ("sizes", "vcpus")} for repo, cfg in REPOS.items()}
        with mock.patch.dict(os.environ, {"REPOS": json.dumps(bare), "REPO_SHARED": json.dumps(shared)}):
            repos, _ = app.config()
        for repo in REPOS:
            self.assertEqual(repos[repo]["sizes"]["sq"], ["c7a.2xlarge", "c7i.2xlarge"], repo)
            self.assertEqual(repos[repo]["vcpus"]["sq"], 8, repo)
            self.assertEqual(app.job_size(repos[repo], ["self-hosted", repos[repo]["label"], "sq"]), "sq")
        self.assertIsNot(repos[COLTON]["sizes"], repos[DOLPHIN]["sizes"], "each repo gets its own map")
        # Launched for in `lq`'s turn: after `lp`, oldest first with `lq`, ahead of `l` and `s`.
        cfg = repos[DOLPHIN]
        sizes = {1: "s", 2: "sq", 3: "lp", 4: "lq", 5: "sq", 6: "l"}
        def github(method, path, pat, body=None):
            if "/jobs" in path:
                run = int(path.split("/runs/")[1].split("/")[0])
                return {"jobs": [{"id": run, "status": "queued", "labels": ["self-hosted", "dolphin", sizes[run]]}]}
            if "status=queued" not in path:
                return {"total_count": 0, "workflow_runs": []}
            return {"total_count": 6, "workflow_runs": [
                {"id": run, "created_at": f"2026-12-12T1{run}:00:00Z"} for run in sizes]}
        app.github = github
        self.assertEqual(app.queued_jobs(DOLPHIN, cfg, "PAT"),
                         [("3", "lp"), ("2", "sq"), ("4", "lq"), ("5", "sq"), ("1", "s"), ("6", "l")])
        self.assertEqual(app.size_vcpus(cfg, "sq"), 8, "counted against the caps as an `s` host")
        # `sp`, `s` with `lp`'s rank (the merge queue's tick): oldest first with `lp`, ahead of an older `lq` or `sq`.
        self.assertEqual(repos[DOLPHIN]["sizes"]["sp"], ["c7a.2xlarge", "c7i.2xlarge"])
        self.assertEqual(app.job_size(cfg, ["self-hosted", "dolphin", "sp"]), "sp")
        self.assertEqual(app.size_vcpus(cfg, "sp"), 8)
        self.assertIn("sp", app.PRIORITY_SIZES)
        sizes.clear()
        sizes.update({1: "lq", 2: "sq", 3: "lp", 4: "sp", 5: "lp", 6: "s"})
        self.assertEqual(app.queued_jobs(DOLPHIN, cfg, "PAT"),
                         [("3", "lp"), ("4", "sp"), ("5", "lp"), ("1", "lq"), ("2", "sq"), ("6", "s")])
        jobs = [(DOLPHIN, str(run), size, run) for run, size in sizes.items()]
        self.assertEqual([item[2] for item in sorted(jobs, key=app.tick_order)], ["lp", "sp", "lp", "lq", "sq", "s"])

    def test_a_single_job_whose_host_died_is_relaunched_without_waiting_out_its_claim(self):
        app, ec2, *_ = load_app()
        self.assertEqual(self.deliver(app)["outcome"], "launched")
        ec2.instances[0]["State"]["Name"] = "terminated"   # the host failed; the job is still queued
        self.assertEqual(self.deliver(app)["outcome"], "launched",
                         "a listed, terminated host's claim must not hold its own job")

    def test_a_scan_stops_at_its_time_share(self):
        app, *_ = load_app()
        calls = []
        app.github = lambda method, path, pat, body=None: calls.append(path) or {"workflow_runs": [], "jobs": []}
        app.DEADLINE[0] = 0   # this repo's share is already spent
        self.assertEqual(app.queued_jobs(DOLPHIN, REPOS[DOLPHIN], "PAT"), [])
        self.assertEqual(calls, [], "no GitHub call may start after the repo's deadline")

    def backlog(self, app, jobs=50, scan_uses_its_whole_share=False, share_ends_after=None):
        """reconcile() over a queue of `jobs`, on a fake clock with 100 s left in the repo's share."""
        clock, calls, scan_deadline = [1000.0], [], []
        app.time = types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
        app.DEADLINE[0] = clock[0] + 100
        app.repo_pat = lambda cfg: "PAT"
        app.reap = lambda repo, cfg, pat, instances, runners, complete=True: []
        app.app_instances = lambda repo: []
        app.list_runners = lambda repo, pat: ({}, True)
        def queued(repo, cfg, pat, running_on=None):
            scan_deadline.append(app.DEADLINE[0] - clock[0])
            if scan_uses_its_whole_share:
                clock[0] = app.DEADLINE[0]
            return [(str(n), "s") for n in range(jobs)]
        app.queued_jobs = queued
        def ensure(repo, cfg, subnets, pat, job_id, size, live, token=None, busy=frozenset()):
            calls.append(job_id)
            if share_ends_after is not None and len(calls) >= share_ends_after:
                clock[0] += 1000
            return ("launched" if len(calls) <= int(cfg["max"]) else "cap"), "tok"
        app.ensure_runner = ensure
        return calls, app.reconcile(DOLPHIN, REPOS[DOLPHIN], ["subnet-a"]), scan_deadline

    def test_reconcile_can_start_a_bounded_launch_late_in_a_short_repo_share(self):
        app, ec2, *_ = load_app()
        # Production: 120 s Lambda, 45 s reserve, five repo shares. Bucket reads spend 5 s
        # and the first queue scan spends 6 s. A 13 s attempt fits the invocation, not the
        # 8 s remaining in this repo's turn. A second job must wait for the next turn.
        clock = [0.0]
        app.time = types.SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 0)
        context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: (120 - clock[0]) * 1000)
        repos, subnets = app.config()
        repos = {DOLPHIN: repos[DOLPHIN], **{f"org/other-{i}": {} for i in range(4)}}
        app.config = lambda: (repos, subnets)

        def buckets(_):
            clock[0] += 5
            return [], []

        def scan(repo, cfg, pat, running_on=None):
            clock[0] += 6
            return [("70", "l"), ("71", "l")]

        run_instances = ec2.run_instances
        def slow_launch(**kwargs):
            clock[0] += app.LAUNCH_ATTEMPT_SECONDS
            return run_instances(**kwargs)

        deadlines = {}
        real_reconcile = app.reconcile
        def reconcile(repo, cfg, subnets):
            deadlines[repo] = app.DEADLINE[0]
            return real_reconcile(repo, cfg, subnets) if repo == DOLPHIN else {"repo": repo, "live": 0}

        app.reconcile_buckets, app.queued_jobs = buckets, scan
        ec2.run_instances, app.reconcile = slow_launch, reconcile
        results = app.handler({"reconcile": True}, context)
        self.assertEqual(len(ec2.launched), 1)
        self.assertEqual(results[0]["outcomes"], {"launched": 1, "deferred": 1})
        self.assertEqual(deadlines[DOLPHIN], 19, "bucket reads must count once")
        self.assertEqual(set(deadlines), set(repos))
        self.assertEqual(max(deadlines.values()), 75, "later shares must preserve the Lambda reserve")

    def test_a_reconcile_without_room_before_the_reserve_leaves_queued_jobs_unclaimed(self):
        app, ec2, *_ = load_app()
        app.config = lambda: ({DOLPHIN: REPOS[DOLPHIN]}, [{"subnet_id": "subnet-a", "availability_zone": "az-a"}])
        app.queued_jobs = lambda *args, **kwargs: [("70", "l"), ("71", "l")]
        # Its only repo has a positive turn, but the whole invocation has only ten
        # seconds before its handoff/metrics reserve, too little for RunInstances.
        context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: (app.RESERVE_SECONDS + 10) * 1000)
        result, = app.handler({"reconcile": True}, context)
        self.assertEqual(result["outcomes"], {"deferred": 1})
        self.assertEqual(ec2.launched, [])
        self.assertEqual(app.fake_dynamo.items, {})
        self.assertEqual(app.fake_dynamo.deleted, [], "the controller must not claim and release every waiting job")

    def test_a_backlog_stops_at_the_cap(self):
        app, *_ = load_app()
        calls, result, _ = self.backlog(app)
        cap = int(REPOS[DOLPHIN]["max"])
        self.assertEqual(len(calls), cap + 1, "every job after the first 'cap' would only repeat the same scans")
        self.assertEqual(result["outcomes"], {"launched": cap, "cap": 1})

    def test_a_backlog_stops_at_the_time_share(self):
        app, *_ = load_app()
        calls, result, _ = self.backlog(app, share_ends_after=1)
        self.assertEqual(calls, ["0"], "no job may be processed after the repo's deadline")
        self.assertEqual(result["outcomes"], {"launched": 1, "deferred": 1})

    def test_a_scan_that_uses_its_whole_budget_still_leaves_time_to_launch(self):
        app, *_ = load_app()
        calls, result, scan = self.backlog(app, scan_uses_its_whole_share=True)
        self.assertEqual(scan, [50.0], "the scan gets half the share")
        self.assertEqual(result["outcomes"]["launched"], int(REPOS[DOLPHIN]["max"]),
                         "jobs the scan found must be launched, not dropped at the deadline")

    def test_a_stale_snapshot_does_not_relaunch_a_listed_host(self):
        # The invocation's `live` was taken before the host was listed; the claim-cleanup listing
        # sees it. The job has a host: releasing the claim and launching again is a duplicate.
        app, ec2, *_ = load_app()
        self.assertEqual(self.deliver(app)["outcome"], "launched")
        outcome, _ = app.ensure_runner(COLTON, REPOS[COLTON], app.config()[1], "PAT", "7", "xl", [])
        self.assertEqual(outcome, "exists")
        self.assertEqual(len(ec2.launched), 1)

    def test_an_older_host_of_the_same_job_does_not_release_a_newer_claim(self):
        app, ec2, *_ = load_app()
        self.assertEqual(self.deliver(app)["outcome"], "launched")
        first = ec2.instances[0]
        first["State"]["Name"] = "terminated"   # the host died; the job is still queued
        self.assertEqual(self.deliver(app)["outcome"], "launched")
        ec2.instances = [first]   # the relaunch is not listed yet; only the dead host is
        self.assertEqual(self.deliver(app)["outcome"], "claimed",
                         "the dead host's JobId must not release the relaunch's claim")
        self.assertEqual(len(ec2.launched), 2)

    def test_a_failed_credential_handoff_terminates_and_tries_nothing_else(self):
        app, ec2, ssm, _ = load_app()
        ssm.fail_put = True
        self.assertEqual(self.deliver(app)["outcome"], "failed")
        self.assertEqual(len(ec2.launched), 1)
        self.assertEqual(ec2.terminated, [ec2.instances[0]["InstanceId"]])

    def test_other_repos_completions_and_foreign_labels_are_ignored(self):
        app, ec2, *_ = load_app()
        self.assertEqual(self.deliver(app, repo="ejc3/fcvm"), {"ignored": "repo"})
        # A completion is read only for a failed or cancelled job (SpotRerunTests); this one names no conclusion.
        self.assertEqual(self.deliver(app, action="completed"), {"ignored": "conclusion"})
        self.assertEqual(self.deliver(app, action="in_progress"), {"ignored": "action"})
        self.assertEqual(self.deliver(app, labels=("self-hosted", "ARM64")), {"ignored": "labels"})
        self.assertEqual(ec2.launched, [])

    def test_a_stale_delivery_for_a_job_no_longer_queued_launches_nothing(self):
        app, ec2, *_ = load_app()
        app.github.job_status[7] = "completed"   # the reconcile already ran it; the delivery waited
        self.assertEqual(self.deliver(app), {"ignored": "no longer queued"})
        self.assertEqual(ec2.launched, [])

    def test_a_delivery_for_a_job_github_does_not_show_launches_nothing_and_does_not_raise(self):
        app, ec2, *_ = load_app()
        app.github.job_status[7] = 404   # deleted with its run, or not the controller token's to see
        self.assertEqual(self.deliver(app), {"ignored": "job not found"})
        self.assertEqual(ec2.launched, [])
        app.github.job_status[7] = 410
        self.assertEqual(self.deliver(app), {"ignored": "job not found"})
        app.github.job_status[7] = 502   # any other GitHub failure still fails the invocation
        with self.assertRaises(urllib.error.HTTPError):
            self.deliver(app)

    def test_instance_metadata_exposes_tags_so_inspector_honours_its_exclusion(self):
        app, ec2, *_ = load_app()
        self.deliver(app)
        (kw,) = ec2.launched
        self.assertEqual(kw["MetadataOptions"]["InstanceMetadataTags"], "enabled")
        self.assertEqual(kw["MetadataOptions"]["HttpTokens"], "required")

    def test_a_delivery_is_bounded_by_the_invocation_and_leaves_no_claim(self):
        app, ec2, *_ = load_app()
        context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: (app.RESERVE_SECONDS - 5) * 1000)
        event = {"repo": COLTON, "action": "queued", "workflow_job": {"id": 7, "labels": ["self-hosted", "cc-games", "xl"]}}
        self.assertEqual(app.handler(event, context)["outcome"], "out of time")
        self.assertEqual(ec2.launched, [])
        self.assertEqual(app.fake_dynamo.items, {}, "a claim left behind would block the job for 15 minutes")
        self.assertEqual(app.DEADLINE[0], float("inf"))

    def test_no_token_yet_launches_nothing(self):
        app, ec2, *_ = load_app(tokens={})
        self.assertEqual(self.deliver(app), {"skipped": "no controller token"})
        self.assertEqual(ec2.launched, [])


class ParallelDeliveryTests(unittest.TestCase):
    """ejc3/aws#1401: github-app-runner takes deliveries several at a time. Each test runs a second delivery in the
    middle of the first, at the point where the two would race, as two concurrent invocations would."""

    def deliver(self, app, job, repo=COLTON, labels=("self-hosted", "cc-games", "xl")):
        return app.handler({"repo": repo, "action": "queued", "workflow_job": {"id": job, "labels": list(labels)}}, None)

    @contextlib.contextmanager
    def clock(self, app):
        """A clock that a wait advances, so a wait for the lock runs out of the invocation's time at once."""
        t = [1000.0]
        with mock.patch.object(app.time, "monotonic", lambda: t[0]), \
                mock.patch.object(app.time, "sleep", lambda s: t.__setitem__(0, t[0] + s)):
            yield t

    def during_first_claim(self, app, second):
        """Run `second()` when the first delivery writes its job's claim: after it has read the claims and the listing
        and found room, before its claim is stored. Returns where second()'s result is kept."""
        dynamo, results = app.fake_dynamo, []
        put = dynamo.put_item

        def racing_put(**kw):
            item = kw["Item"]
            if not results and kw["TableName"] == "github-app-runner-claims" and item["job"]["S"].isdigit():
                results.append(None)   # once: the second delivery's own claim must not start a third
                results[0] = second()
            return put(**kw)
        dynamo.put_item = racing_put
        return results

    def lock_refusals(self, app):
        return [d["Value"] for _, data in app.fake_cloudwatch.metrics for d in data
                if d["MetricName"] == "LaunchRefusals" and d["Dimensions"] == [{"Name": "Reason", "Value": "decision-lock"}]]

    def test_two_deliveries_for_one_job_at_once_launch_one_host(self):
        app, ec2, *_ = load_app()
        second = self.during_first_claim(app, lambda: self.deliver(app, 7))
        with self.clock(app), contextlib.redirect_stdout(io.StringIO()):
            first = self.deliver(app, 7)
        self.assertEqual(len(ec2.launched), 1, (first, second))
        self.assertIn("launched", (first["outcome"], second[0]["outcome"]), (first, second))

    def test_a_redelivery_while_the_first_is_launching_launches_nothing(self):
        app, ec2, *_ = load_app()
        run, second = ec2.run_instances, []

        def racing_run(**kw):
            if not second:
                second.append(self.deliver(app, 7))
            return run(**kw)
        ec2.run_instances = racing_run
        self.assertEqual(self.deliver(app, 7)["outcome"], "launched")
        self.assertEqual(second[0]["outcome"], "claimed", "the first delivery's claim covers the job while it launches")
        self.assertEqual(len(ec2.launched), 1)

    def test_two_deliveries_for_different_jobs_at_once_cannot_pass_the_cap(self):
        # colton-games' cap is 3 and two hosts run. Both deliveries would see room for one more: one may launch.
        app, ec2, *_ = load_app()
        ec2.instances += [instance(f"i-{n}", COLTON, str(100 + n), 1) for n in range(2)]
        second = self.during_first_claim(app, lambda: self.deliver(app, 8))
        with self.clock(app), contextlib.redirect_stdout(io.StringIO()):
            first = self.deliver(app, 7)
        self.assertEqual(len(ec2.launched), 1, f"the cap of 3 was passed: {first}, {second}")
        self.assertEqual((first["outcome"], second[0]["outcome"]), ("launched", "out of time"))
        self.assertEqual({k for k in app.fake_dynamo.items if k[0] == "__decide__"}, set(), "the lock is dropped")
        self.assertEqual(self.lock_refusals(app), [1], "a decision that never got the lock is counted")

    @contextlib.contextmanager
    def after_listing(self, app, ec2, others):
        """The fleet as a decision sees it when `others(clock)` runs between EC2's answer and the decision: its listing is
        from before them (#1465). `clock` moves the invocation's clock and the date together."""
        t, listing = [0.0], ec2.get_paginator
        start = app.now()

        def paginator(name):
            real = listing(name)

            def paginate(**kw):
                pages = [{"Reservations": [{"Instances": [dict(i, State=dict(i["State"])) for i in r["Instances"]]}
                                           for r in page["Reservations"]]} for page in real.paginate(**kw)]
                if not ran:
                    ran.append(True)
                    others(t)
                return pages
            return types.SimpleNamespace(paginate=paginate)
        ran = []
        ec2.get_paginator = paginator
        run = ec2.run_instances

        def launched_now(**kw):
            before = len(ec2.instances)
            answer = run(**kw)
            for i in ec2.instances[before:]:
                i["LaunchTime"] = app.now()
            return answer
        ec2.run_instances = launched_now
        with mock.patch.object(app.time, "monotonic", lambda: 1000.0 + t[0]), \
                mock.patch.object(app.time, "sleep", lambda s: t.__setitem__(0, t[0] + s)), \
                mock.patch.object(app, "now", lambda: start + timedelta(seconds=t[0])), \
                contextlib.redirect_stdout(io.StringIO()):
            yield

    def other(self, app, job, busy=frozenset()):
        """A decision of another invocation, which holds no listing of ours."""
        held = dict(app.LISTINGS)
        app.LISTINGS.clear()
        try:
            return app.ensure_runner(COLTON, REPOS[COLTON], app.config()[1], "PAT", str(job), "xl", [], busy=busy)[0]
        finally:
            app.LISTINGS.clear()
            app.LISTINGS.update(held)

    def test_a_claim_outlives_every_listing_that_does_not_show_its_host(self):
        # The cap is 3 and one host runs. While this decision holds a listing with that one, two others launch, and the
        # second lists the first's host. Its claim must stay: nothing else shows this decision that host.
        app, ec2, *_ = load_app()
        ec2.instances.append(instance("i-old", COLTON, "100", 1))
        seen = []
        with self.after_listing(app, ec2, lambda t: seen.extend([self.other(app, 8), self.other(app, 9)])):
            last = self.deliver(app, 7)
        self.assertEqual(seen, ["launched", "launched"])
        self.assertEqual((last["outcome"], len(ec2.launched)), ("cap", 2), "a third would be over the cap of 3")

    def test_a_jobs_claim_is_not_replaced_while_a_listing_may_lack_its_host(self):
        # As above, but the second launch would be for the same job, whose host is known to run another job.
        app, ec2, *_ = load_app()
        ec2.instances.append(instance("i-old", COLTON, "100", 1))
        seen = []

        def others(t):
            seen.append(self.other(app, 8))
            seen.append(self.other(app, 8, busy=frozenset({ec2.instances[-1]["InstanceId"]})))
        with self.after_listing(app, ec2, others):
            self.deliver(app, 7)
        self.assertEqual(seen, ["launched", "host taken"])
        self.assertLessEqual(1 + len(ec2.launched), 3, "over the cap of 3")

    def contended(self, app, listing_seconds, lock_free):
        """A clock on which a listing takes `listing_seconds(n)` for the n-th, and the lock is taken except when
        `lock_free(t)`; returns the clock."""
        t, calls = [0.0], [0]
        listed, take = app.fleet_listing, app.take_lock

        def fleet_listing(repo, cfg, fresh=False):
            if fresh or not app.LISTINGS:
                calls[0] += 1
                got = listed(repo, cfg, fresh)
                t[0] += listing_seconds(calls[0])
                return got
            return listed(repo, cfg, fresh)
        for patch in (mock.patch.object(app, "fleet_listing", fleet_listing),
                      mock.patch.object(app, "take_lock", lambda scope: take(scope) if lock_free(t[0]) else None),
                      mock.patch.object(app.time, "monotonic", lambda: 1000.0 + t[0]),
                      mock.patch.object(app.time, "sleep", lambda s: t.__setitem__(0, t[0] + s)),
                      contextlib.redirect_stdout(io.StringIO())):
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)
        return t

    def test_a_refusal_stands_when_the_second_look_cannot_get_the_lock(self):
        app, ec2, *_ = load_app()
        ec2.instances += [instance(f"i-{n}", COLTON, str(100 + n), 1) for n in range(3)]   # at the cap of 3
        self.contended(app, lambda n: 1 if n == 1 else 4, lambda t: 6 <= t < 7)
        self.assertEqual(app.ensure_runner(COLTON, REPOS[COLTON], SUBNETS, "PAT", "7", "xl", [])[0], "cap")
        self.assertFalse(app.REFUSALS.get("decision-lock"), "it had its answer: not a refusal at the lock")

    def test_a_refusal_stands_when_the_second_look_fails(self):
        app, *_ = load_app()
        self.contended(app, lambda n: 1 if n == 1 else 4, lambda t: t >= 7)
        with mock.patch.object(app, "decide", side_effect=[("cap", None, None), RuntimeError("DynamoDB")]):
            self.assertEqual(app.ensure_runner(COLTON, REPOS[COLTON], SUBNETS, "PAT", "7", "xl", [])[0], "cap")
        with mock.patch.object(app, "decide", side_effect=RuntimeError("DynamoDB")), self.assertRaises(RuntimeError):
            app.ensure_runner(COLTON, REPOS[COLTON], SUBNETS, "PAT", "7", "xl", [])

    def test_a_refusal_looked_at_twice_is_counted_once(self):
        for free in (lambda t: t >= 6, lambda t: 6 <= t < 7):   # the second look gets the lock, or does not
            app, *_ = load_app()
            app.count_refusal("pool-hosts")   # an earlier job's
            self.contended(app, lambda n: 1 if n == 1 else 4, free)
            refuse = lambda *a, **k: (app.count_refusal("pool-hosts"), ("cap", None, None))[1]
            with mock.patch.object(app, "decide", side_effect=refuse) as looks:
                self.assertEqual(app.ensure_runner(COLTON, REPOS[COLTON], SUBNETS, "PAT", "7", "xl", [])[0], "cap")
            self.assertEqual(looks.call_count, 1 if not free(20) else 2)
            self.assertEqual(app.REFUSALS, {"pool-hosts": 2})

    def test_a_decision_whose_listing_grew_too_old_waits_for_the_lock_again(self):
        app, ec2, *_ = load_app()
        self.contended(app, lambda n: 9 if n == 1 else 3, lambda t: 22 <= t < 23 or t >= 30)
        self.assertEqual(app.ensure_runner(COLTON, REPOS[COLTON], SUBNETS, "PAT", "7", "xl", [])[0], "launched")

    def test_a_job_whose_host_was_just_taken_keeps_its_place_in_the_queue(self):
        # Its claim stays until the host is settled, so this round launches nothing for it: the next must find it.
        app, ec2, *_ = load_app()
        self.assertEqual(self.deliver(app, 8)["outcome"], "launched")
        taken = frozenset({ec2.instances[-1]["InstanceId"]})
        self.assertEqual(app.ensure_runner(COLTON, REPOS[COLTON], SUBNETS, "PAT", "8", "xl", [], busy=taken)[0], "host taken")
        self.assertIn("host taken", app.WAITING_OUTCOMES)
        self.assertIn("host taken", app.TICK_HANDLED)
        scanned = {"read": "before", "ages": {"8": 40.0}}
        with mock.patch.object(app, "next_cursor", return_value="before") as cursor, \
                mock.patch.object(app, "save_waiting") as saved:
            app.record_scan(COLTON, REPOS[COLTON], scanned, [("8", "xl")], {"8": "host taken"}, [], taken, {})
        self.assertEqual(cursor.call_args.args[1], {"8"})
        self.assertEqual(saved.call_args.args[1], {"8": ("xl", 40.0)})
        # Its wait is bounded by design, so it does not raise the alarm on lq jobs waiting with room in the pool.
        for outcome, seconds in (("host taken", 0), ("failed", 400)):
            result = {}
            with mock.patch.object(app, "next_cursor", return_value="before"), mock.patch.object(app, "save_waiting"):
                app.record_scan(COLTON, REPOS[COLTON], {"read": "before", "ages": {"8": 400.0}}, [("8", "lq")],
                                {"8": outcome}, [], taken, result)
            self.assertEqual((result["oldest_uncapped_lq_s"], result["oldest_queued_s"]), (seconds, 400))

    def test_a_listing_too_old_to_count_with_is_read_again(self):
        # EC2 takes 5 minutes to answer. By then the first of the two hosts launched meanwhile has lost its claim.
        app, ec2, *_ = load_app()
        ec2.instances.append(instance("i-old", COLTON, "100", 1))
        seen = []

        def others(t):
            seen.append(self.other(app, 8))
            t[0] += app.CLAIM_DROP_SECONDS + 1
            seen.append(self.other(app, 9))
        with self.after_listing(app, ec2, others):
            last = self.other(app, 7)   # as a round decides, with minutes to go
        self.assertEqual(seen, ["launched", "launched"])
        self.assertNotIn((COLTON, "8"), app.fake_dynamo.items, "the case this is about")
        self.assertEqual((last, len(ec2.launched)), ("cap", 2))

    def test_a_delivery_waits_for_the_lock_and_then_decides(self):
        app, ec2, *_ = load_app()
        other = app.take_lock("repo:" + COLTON)
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            app.drop_lock("repo:" + COLTON, other)   # the other invocation finishes its decision
        with mock.patch.object(app.time, "sleep", sleep):
            self.assertEqual(self.deliver(app, 7)["outcome"], "launched")
        self.assertEqual(len(waits), 1)
        self.assertTrue(0 < waits[0] <= 1, waits)

    def test_a_lock_held_until_the_invocations_time_runs_out_launches_nothing_and_leaves_the_holders_lock(self):
        app, ec2, *_ = load_app()
        other = app.take_lock("repo:" + COLTON)
        with self.clock(app) as t, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.deliver(app, 7)["outcome"], "out of time")
        self.assertEqual(ec2.launched, [])
        self.assertIn("before the decision lock repo:" + COLTON, out.getvalue())
        self.assertEqual(app.fake_dynamo.items[("__decide__", "repo:" + COLTON)]["nonce"]["S"], other)
        self.assertEqual({k for k in app.fake_dynamo.items if k[0] != "__decide__"}, set(), "no claim was taken")
        waited = t[0] - 1000.0
        self.assertGreaterEqual(waited, app.LOCK_MAX_WAIT_SECONDS, "waits up to the decision-lock cap")
        self.assertLess(waited, app.LOCK_MAX_WAIT_SECONDS + 2, "caps the wait well below the invocation deadline so slots recycle (#1404)")
        self.assertEqual(self.lock_refusals(app), [1])
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "app_runner_decision_lock" \{.*?\n\}', APP_TF, re.S)
        self.assertIsNotNone(alarm)
        # 5 in five minutes was a normal hour's most; one burst that kept jobs waiting had 21 (#1465).
        for line in ('dimensions          = { Reason = "decision-lock" }', "threshold           = 10", "evaluation_periods  = 1",
                     "period              = 300", 'statistic           = "Sum"'):
            self.assertIn(line, alarm.group())

    def test_a_stale_job_record_is_reread_under_the_lock_after_a_long_lock_wait(self):
        # #1404: a delivery that waited > LOCK_STALE_RECORD_SECONDS for the lock re-checks GitHub under the lock
        # rather than launching (or renewing a group wait) for a job cancelled while it waited.
        app, ec2, *_ = load_app()
        other = app.take_lock("repo:" + COLTON)
        t = [1000.0]

        def sleep(seconds):
            t[0] += app.LOCK_STALE_RECORD_SECONDS + 1.0
            app.github.job_status[7] = "completed"   # cancelled/completed while waiting on the lock
            app.drop_lock("repo:" + COLTON, other)

        with mock.patch.object(app.time, "monotonic", lambda: t[0]), \
                mock.patch.object(app.time, "sleep", sleep), \
                contextlib.redirect_stdout(io.StringIO()):
            result = self.deliver(app, 7)
        self.assertEqual(result["outcome"], "not queued")
        self.assertEqual(ec2.launched, [], "must not launch a host for a job that ended while waiting on the lock")
        job_reads = [c for c in app.github.calls if c[1] == f"/repos/{COLTON}/actions/jobs/7"]
        self.assertEqual(len(job_reads), 2, "read once before the lock and re-read under the lock after a long wait")

    def test_a_lock_a_crashed_holder_left_lapses(self):
        app, ec2, *_ = load_app()
        t = int(NOW.timestamp())
        app.fake_dynamo.items[("__decide__", "repo:" + COLTON)] = {
            "repo": {"S": "__decide__"}, "job": {"S": "repo:" + COLTON}, "nonce": {"S": "gone"},
            "expires_at": {"N": str(t - 1)}}
        self.assertEqual(self.deliver(app, 7)["outcome"], "launched")

    def test_a_lock_lasts_as_long_as_the_function_can_run(self):
        # A lock must not lapse under a holder that is still deciding: both functions time out at 120 s.
        for name in ("runner_app", "runner_app_reconcile"):
            fn = re.search(r'resource "aws_lambda_function" "%s" \{.*?\n\}' % name, APP_TF, re.S).group()
            self.assertIn("timeout          = 120\n", fn, name)
        app, *_ = load_app()
        self.assertGreaterEqual(app.LOCK_SECONDS, 120)

    def test_the_lock_is_dropped_when_the_decision_fails(self):
        app, ec2, *_ = load_app()
        with mock.patch.object(app, "active_claims", side_effect=RuntimeError("dynamodb down")):
            with self.assertRaises(RuntimeError):
                self.deliver(app, 7)
        self.assertEqual(app.fake_dynamo.items, {})
        self.assertEqual(app.fake_dynamo.dropped_locks, [("__decide__", "repo:" + COLTON)])

    def test_a_lock_stored_with_its_answer_lost_is_dropped(self):
        app, ec2, *_ = load_app()
        put = app.fake_dynamo.put_item

        def stored_then_timed_out(**kw):
            put(**kw)
            if kw["Item"]["repo"]["S"] == "__decide__":
                raise TimeoutError("Read timeout on endpoint URL")
        app.fake_dynamo.put_item = stored_then_timed_out
        with self.assertRaises(TimeoutError):
            self.deliver(app, 7)
        self.assertEqual(app.fake_dynamo.items, {}, "a lock nobody holds would block the scope for LOCK_SECONDS")
        self.assertEqual(ec2.launched, [])

    def test_a_host_that_ended_while_the_decision_waited_does_not_count(self):
        # colton-games at its cap of 3 when the delivery listed its hosts; one ended while it waited for the lock.
        app, ec2, *_ = load_app()
        ec2.instances += [instance(f"i-{n}", COLTON, str(100 + n), 1) for n in range(3)]
        live = app.app_instances(COLTON)
        ec2.instances[0] = {**ec2.instances[0], "State": {"Name": "terminated"}}
        outcome, _ = app.ensure_runner(COLTON, app.config()[0][COLTON], app.config()[1], "PAT-COLTON", "7", "xl",
                                       [dict(i) for i in live])
        self.assertEqual(outcome, "launched")
        # And a host of this very job that ended no longer covers it: GitHub, asked, still shows it queued.
        app, ec2, *_ = load_app()
        ec2.instances.append(instance("i-old", COLTON, "7", 5))
        live = app.app_instances(COLTON)
        ec2.instances[0] = {**ec2.instances[0], "State": {"Name": "terminated"}}
        outcome, _ = app.ensure_runner(COLTON, app.config()[0][COLTON], app.config()[1], "PAT-COLTON", "7", "xl",
                                       [dict(i) for i in live])
        self.assertEqual(outcome, "launched")

    def test_a_claim_taken_over_is_not_released_by_its_first_holder(self):
        app, *_ = load_app()
        first = app.claim(COLTON, "7", 64)
        app.fake_dynamo.items[(COLTON, "7")]["nonce"] = {"S": "second-holder"}   # released and claimed again
        with contextlib.redirect_stdout(io.StringIO()):
            app.release(COLTON, "7", first)
        self.assertEqual(app.fake_dynamo.items[(COLTON, "7")]["nonce"]["S"], "second-holder")
        app.release(COLTON, "7", "second-holder")
        self.assertEqual(app.fake_dynamo.items, {})

    def test_two_launches_remembering_refused_pools_at_once_keep_both(self):
        app, *_ = load_app()
        mine = app.refused_pools()   # read before the other launch's write
        app.remember_refused(app.refused_pools(), "c7a.16xlarge", "us-west-1c")
        app.remember_refused(mine, "c7i.16xlarge", "us-west-1a")
        self.assertEqual(set(app.refused_pools()), {"c7a.16xlarge@us-west-1c", "c7i.16xlarge@us-west-1a"})

    def test_a_budget_group_decides_under_one_lock_and_other_repos_under_their_own(self):
        app, *_ = load_app()
        self.assertEqual(app.decision_scope(DOLPHIN, {**REPOS[DOLPHIN], "budget_group": "dolphin"}), "group:dolphin")
        self.assertEqual(app.decision_scope("dolphin-labs-hq/dolphin-maps", {"budget_group": "dolphin"}), "group:dolphin")
        self.assertEqual(app.decision_scope(COLTON, REPOS[COLTON]), "repo:" + COLTON)


class ReconcileTests(unittest.TestCase):
    def test_launches_only_for_queued_jobs_with_no_host(self):
        app, ec2, *_ = load_app()
        gh = app.github
        gh.runs[(COLTON, "in_progress")] = [1]
        gh.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]},
                      {"id": 12, "status": "queued", "labels": ["self-hosted", "cc-games", "l"]},
                      {"id": 13, "status": "queued", "labels": ["ubuntu-latest"]},
                      {"id": 14, "status": "in_progress", "labels": ["self-hosted", "cc-games", "xl"]}]
        ec2.instances.append(instance("i-covering12", COLTON, "12", 1, size="l"))
        app.handler({"reconcile": True}, None)
        launched = [{t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}["JobId"] for kw in ec2.launched]
        self.assertEqual(launched, ["11"])

    def test_a_busy_host_tagged_for_a_still_queued_job_does_not_cover_it(self):
        # GitHub gave the host launched for job 11 another job with the same labels (12 names it as its runner). It is
        # busy while 11 is still queued, and an ephemeral runner takes one job: 11 needs its own host.
        app, ec2, *_ = load_app()
        gh = app.github
        gh.runs[(COLTON, "in_progress")] = [1]
        gh.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]},
                      {"id": 12, "status": "in_progress", "runner_name": "i-tagged11",
                       "labels": ["self-hosted", "cc-games", "xl"]}]
        ec2.instances.append(instance("i-tagged11", COLTON, "11", 5))
        gh.runners[COLTON] = {"i-tagged11": {"id": 41, "name": "i-tagged11", "busy": True, "status": "online",
                                             "labels": [{"name": "cc-games"}]}}
        app.handler({"reconcile": True}, None)
        launched = [{t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}["JobId"] for kw in ec2.launched]
        self.assertEqual(launched, ["11"])

    # Issue #531 (2026-10-19): while GitHub's job listing kept saying "queued" for jobs their hosts were already running
    # or had run, each round launched another host per job ("reconcile {'launched': 4}; 6 live" for dolphin-maps).
    def idle_runner(self, name, n, busy=False):
        return {"id": n, "name": name, "busy": busy, "status": "online", "labels": [{"name": "cc-games"}]}

    def launched_jobs(self, ec2):
        return [{t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}["JobId"] for kw in ec2.launched]

    def test_queued_jobs_whose_hosts_are_registered_and_idle_launch_nothing(self):
        app, ec2, *_ = load_app()
        gh = app.github
        gh.runs[(COLTON, "queued")] = [1]
        gh.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]},
                      {"id": 12, "status": "queued", "labels": ["self-hosted", "cc-games", "l"]}]
        ec2.instances += [instance("i-for11", COLTON, "11", 5), instance("i-for12", COLTON, "12", 5, size="l")]
        gh.runners[COLTON] = {"i-for11": self.idle_runner("i-for11", 41), "i-for12": self.idle_runner("i-for12", 42)}
        for _ in range(3):   # however many rounds the jobs stay queued
            result = app.reconcile(COLTON, REPOS[COLTON], app.config()[1])
            self.assertEqual(result["outcomes"], {"exists": 2})
        self.assertEqual(ec2.launched, [])

    def test_a_busy_host_no_in_progress_job_names_still_covers_its_job(self):
        # The incident: i-0716507cf83187940 ran job 118150194548 from 15:36:47 while the listing still said queued at
        # 15:39. Busy, but nothing says it runs ANOTHER job: it covers its own.
        app, ec2, *_ = load_app()
        gh = app.github
        gh.runs[(COLTON, "in_progress")] = [1]
        gh.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]}]
        ec2.instances.append(instance("i-for11", COLTON, "11", 3))
        gh.runners[COLTON] = {"i-for11": self.idle_runner("i-for11", 41, busy=True)}
        result = app.reconcile(COLTON, REPOS[COLTON], app.config()[1])
        self.assertEqual(result["outcomes"], {"exists": 1})
        self.assertEqual(ec2.launched, [], "a busy host running its own still-listed job is not a reason to launch")

    def test_a_job_whose_host_already_ran_it_is_not_relaunched_on_a_stale_listing(self):
        # The incident's other half: job 118150194526 ran at 15:37 on another host and its own host exited, yet the
        # listing said queued at 15:39, 15:49 and 16:01. GitHub's record of the job settles it.
        app, ec2, *_ = load_app()
        gh = app.github
        gh.runs[(COLTON, "in_progress")] = [1]
        gh.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]}]
        gone = instance("i-for11", COLTON, "11", 6)
        gone["State"]["Name"] = "terminated"
        ec2.instances.append(gone)
        gh.job_status[11] = "completed"
        result = app.reconcile(COLTON, REPOS[COLTON], app.config()[1])
        self.assertEqual(result["outcomes"], {"not queued": 1})
        self.assertEqual(ec2.launched, [])
        gh.job_status[11] = "queued"   # its host died with the job really still waiting: it gets another
        result = app.reconcile(COLTON, REPOS[COLTON], app.config()[1])
        self.assertEqual(self.launched_jobs(ec2), ["11"])

    def test_the_cap_counts_registered_idle_hosts(self):
        # Colton's cap is 3: three registered, idle hosts (each tagged for another job) fill it.
        app, ec2, *_ = load_app()
        gh = app.github
        gh.runs[(COLTON, "queued")] = [1]
        gh.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]}]
        ec2.instances += [instance(f"i-{n}", COLTON, str(n), 3) for n in (1, 2, 3)]
        gh.runners[COLTON] = {f"i-{n}": self.idle_runner(f"i-{n}", n) for n in (1, 2, 3)}
        result = app.reconcile(COLTON, REPOS[COLTON], app.config()[1])
        self.assertEqual(result["outcomes"], {"cap": 1})
        self.assertEqual(ec2.launched, [])

    def test_a_job_whose_launch_failed_is_retried_without_asking_github_again(self):
        # Every pool refused: no instance exists, the claim is released, and the next round launches. No host was ever
        # tagged for the job, so its record is not consulted.
        app, ec2, *_ = load_app()
        gh = app.github
        gh.runs[(COLTON, "queued")] = [1]
        gh.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]}]
        ec2.refuse = set(SIZES["xl"])
        result = app.reconcile(COLTON, REPOS[COLTON], app.config()[1])
        self.assertEqual(result["outcomes"], {"failed": 1})
        self.assertEqual(app.fake_dynamo.items, {}, "a definite failure leaves no claim")
        ec2.refuse = set()
        result = app.reconcile(COLTON, REPOS[COLTON], app.config()[1])
        self.assertEqual(result["outcomes"], {"launched": 1})
        self.assertEqual(self.launched_jobs(ec2), ["11"])
        self.assertFalse([c for c in gh.calls if c[1].endswith("/actions/jobs/11")])

    def test_the_cap_counts_hosts_not_job_tags(self):
        # Dolphin's cap is 3: two hosts tagged for job 5 (one busy on another job) and one for 6.
        app, ec2, *_ = load_app()
        hosts = [instance("i-a", DOLPHIN, "5", 5, size="l"), instance("i-b", DOLPHIN, "5", 5, size="l"),
                 instance("i-c", DOLPHIN, "6", 5, size="l")]
        ec2.instances += hosts
        outcome, _ = app.ensure_runner(DOLPHIN, REPOS[DOLPHIN], app.config()[1], "PAT", "5", "l", list(hosts),
                                       busy=frozenset({"i-a", "i-b"}))
        self.assertEqual(outcome, "cap", "three hosts are three slots, whatever their tags")
        self.assertEqual(ec2.launched, [])

    def test_a_burst_the_listing_has_not_caught_up_with_fills_the_cap_exactly(self):
        # Each launch is in `live` and holds a claim until EC2 lists it: one slot, not two.
        app, ec2, *_ = load_app()
        ec2.listing_lags = True
        gh = app.github
        gh.runs[(DOLPHIN, "queued")] = [1]
        gh.jobs[1] = [{"id": 100 + n, "status": "queued", "labels": ["self-hosted", "dolphin", "l"]} for n in range(5)]
        result = app.reconcile(DOLPHIN, REPOS[DOLPHIN], app.config()[1])
        self.assertEqual(len(ec2.launched), int(REPOS[DOLPHIN]["max"]))
        self.assertEqual(result["outcomes"], {"launched": int(REPOS[DOLPHIN]["max"]), "cap": 1})

    def test_one_repos_failure_does_not_stop_the_other_and_counts_are_published(self):
        app, *_ = load_app()
        real = app.reconcile
        def flaky(repo, cfg, subnets):
            if repo == COLTON:
                raise RuntimeError("HTTP Error 401: Bad credentials")
            return real(repo, cfg, subnets)
        app.reconcile = flaky
        with self.assertRaisesRegex(RuntimeError, "reconcile failed for CoderColton/colton-games"):
            app.handler({"source": "aws.events"}, None)
        namespace, data = app.fake_cloudwatch.metrics[-1]
        self.assertEqual(namespace, "GitHubAppRunner")
        repos = {d["Dimensions"][0]["Value"] for d in data}
        self.assertIn(DOLPHIN, repos, "the healthy repo was still reconciled and counted")
        self.assertNotIn("ALL", repos, "a total that counts the failed repo as zero would hide its hosts")

    def test_every_repo_goes_first_in_turn(self):
        app, *_ = load_app()
        repos = ["a", "b", "c", "d", "e"]
        firsts = [app.rotated(repos, n)[0] for n in range(10)]
        self.assertEqual(firsts, repos + repos, "a reversal alone never puts the middle repo first")
        for n in range(5):
            self.assertEqual(sorted(app.rotated(repos, n)), repos, "a rotation keeps every repo exactly once")
        self.assertEqual(app.rotated([], 3), [])

    def test_the_round_number_picks_the_first_repo(self):
        app, *_ = load_app()
        order = []
        app.reconcile = lambda repo, cfg, subnets: order.append(repo) or {"repo": repo, "live": 0}
        served = list(app.config()[0])
        for n in range(len(served)):
            order.clear()
            app.time = types.SimpleNamespace(monotonic=time.monotonic, time=lambda n=n: n * 120.0 + 1)
            app.handler({"reconcile": True}, None)
            self.assertEqual(order[0], served[n % len(served)])
            self.assertEqual(sorted(order), sorted(served))

    def test_a_round_that_counted_every_repo_publishes_the_total(self):
        app, ec2, *_ = load_app()
        ec2.instances.append(instance("i-busy", COLTON, "4", 30))
        app.github.runners[COLTON] = {"i-busy": {"id": 32, "name": "i-busy", "busy": True, "status": "online",
                                                 "labels": [{"name": "cc-games"}]}}
        app.handler({"reconcile": True}, None)
        _, data = app.fake_cloudwatch.metrics[-1]
        counts = {d["Dimensions"][0]["Value"]: d["Value"] for d in data if d["MetricName"] == "LiveRunners"}
        self.assertEqual(counts, {COLTON: 1, DOLPHIN: 0, IMAGINE: 0, "ALL": 1})

    def test_no_aws_call_or_github_request_starts_after_the_deadline(self):
        app, *_ = load_app()
        app.DEADLINE[0] = 0
        with self.assertRaises(app.OutOfTime):
            app.listed_instances(COLTON)
        with self.assertRaises(app.OutOfTime):
            app.real_github("GET", f"/repos/{COLTON}/actions/runners", "PAT")
        app.fake_dynamo.items[(COLTON, "7")] = {"expires_at": {"N": "0"}, "nonce": {"S": "mine"}}
        app.release(COLTON, "7", "mine")
        self.assertEqual(app.fake_dynamo.deleted, [(COLTON, "7")], "releasing a claim must still finish")

    def test_a_reconcile_that_runs_out_of_time_mid_job_stops_and_reports_its_count(self):
        app, ec2, *_ = load_app()
        gh = app.github
        gh.runs[(COLTON, "queued")] = [1]
        gh.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]}]
        ec2.instances.append(instance("i-busy", COLTON, "4", 30))
        gh.runners[COLTON] = {"i-busy": {"id": 32, "name": "i-busy", "busy": True, "status": "online",
                                         "labels": [{"name": "cc-games"}]}}
        app.DEADLINE[0] = time.monotonic() + 100
        def slow_claims(repo):
            app.DEADLINE[0] = 0   # the claims query returned after the repo's deadline
            return {}
        app.active_claims = slow_claims
        result = app.reconcile(COLTON, REPOS[COLTON], app.config()[1])
        self.assertEqual(result["stopped"], "no time left")
        self.assertEqual(result["live"], 1)
        self.assertEqual(ec2.launched, [])

    def test_a_launch_ec2_accepted_is_handed_its_credential_past_the_deadline(self):
        app, ec2, ssm, _ = load_app()
        app.DEADLINE[0] = time.monotonic() + 100
        real = ec2.run_instances
        def accepted_late(**kw):
            out = real(**kw)
            app.DEADLINE[0] = 0
            return out
        ec2.run_instances = accepted_late
        outcome, _ = app.ensure_runner(COLTON, REPOS[COLTON], app.config()[1], "PAT", "7", "xl", [])
        self.assertEqual(outcome, "launched", "a host without its credential would idle until reaped")
        self.assertEqual(ec2.terminated, [])

    def test_reaps_unregistered_idle_and_overage_hosts_and_offline_ghosts(self):
        app, ec2, *_ = load_app()
        ec2.instances += [instance("i-booting", COLTON, "1", 3), instance("i-neverup", COLTON, "2", 11),
                          instance("i-idle", COLTON, "3", 12), instance("i-busy", COLTON, "4", 60),
                          instance("i-ancient", COLTON, "5", 200)]
        label = [{"name": "cc-games"}]
        app.github.runners[COLTON] = {
            "i-idle": {"id": 31, "name": "i-idle", "busy": False, "status": "online", "labels": label},
            "i-busy": {"id": 32, "name": "i-busy", "busy": True, "status": "online", "labels": label},
            "i-ancient": {"id": 33, "name": "i-ancient", "busy": True, "status": "online", "labels": label},
            "i-gone": {"id": 34, "name": "i-gone", "busy": False, "status": "offline", "labels": label},
            "i-notours": {"id": 35, "name": "i-notours", "busy": False, "status": "offline", "labels": [{"name": "other"}]},
        }
        app.handler({"reconcile": True}, None)
        self.assertEqual(sorted(ec2.terminated), ["i-ancient", "i-idle", "i-neverup"])
        deleted = sorted(p for m, p, _ in app.github.calls if m == "DELETE")
        self.assertEqual(deleted, [f"/repos/{COLTON}/actions/runners/{n}" for n in (31, 33, 34)])


    def test_a_terminate_that_ends_past_the_deadline_leaves_the_runner_record_for_next_round(self):
        app, ec2, *_ = load_app()
        real = ec2.terminate_instances
        def slow(InstanceIds):
            real(InstanceIds)
            app.DEADLINE[0] = 0   # the call returned after the repo's share ended
        ec2.terminate_instances = slow
        # Over its lifetime (terminated first, even while busy); its record is deleted after.
        runner = {"i-ancient": {"id": 33, "name": "i-ancient", "busy": True, "status": "online", "labels": [{"name": "cc-games"}]}}
        app.reap(COLTON, REPOS[COLTON], "PAT", [instance("i-ancient", COLTON, "5", 200)], runner)
        self.assertEqual(ec2.terminated, ["i-ancient"])
        self.assertEqual(app.github.calls, [], "no DELETE may start after the deadline")

    def test_an_idle_runner_is_deregistered_before_its_host_is_terminated(self):
        app, ec2, *_ = load_app()
        order = []
        real_terminate, real_github = ec2.terminate_instances, app.github
        ec2.terminate_instances = lambda InstanceIds: order.append("terminate") or real_terminate(InstanceIds)
        app.github = lambda method, path, pat, body=None: order.append(method) or real_github(method, path, pat, body)
        runner = {"i-idle": {"id": 31, "name": "i-idle", "busy": False, "status": "online", "labels": [{"name": "cc-games"}]}}
        app.reap(COLTON, REPOS[COLTON], "PAT", [instance("i-idle", COLTON, "3", 12)], runner)
        self.assertEqual(order, ["DELETE", "terminate"], "terminating first can kill a job taken since the listing")

    def test_a_runner_that_took_a_job_since_the_listing_keeps_its_host(self):
        # GitHub refuses to deregister a runner that is running a job.
        app, ec2, *_ = load_app()
        def github(method, path, pat, body=None):
            raise urllib.error.HTTPError(path, 422, "runner is running a job", {}, None)
        app.github = github
        runner = {"i-idle": {"id": 31, "name": "i-idle", "busy": False, "status": "online", "labels": [{"name": "cc-games"}]}}
        keep = app.reap(COLTON, REPOS[COLTON], "PAT", [instance("i-idle", COLTON, "3", 12)], runner)
        self.assertEqual(ec2.terminated, [])
        self.assertEqual([i["InstanceId"] for i in keep], ["i-idle"])

    def test_no_ec2_scan_starts_after_a_runner_listing_that_ended_past_the_deadline(self):
        app, *_ = load_app()
        scanned = []
        def listing(repo, pat):
            app.DEADLINE[0] = 0
            return {}, True
        app.list_runners = listing
        app.app_instances = lambda repo: scanned.append(repo) or []
        self.assertEqual(app.reconcile(COLTON, REPOS[COLTON], []), {"repo": COLTON, "skipped": "no time left"})
        self.assertEqual(scanned, [])

    def test_a_host_that_registered_after_the_listing_is_not_killed(self):
        app, ec2, *_ = load_app()
        app.github.runners[COLTON] = {"i-late": {"id": 51, "name": "i-late", "busy": True, "status": "online",
                                                 "labels": [{"name": "cc-games"}]}}
        keep = app.reap(COLTON, REPOS[COLTON], "PAT", [instance("i-late", COLTON, "8", 11)], {})
        self.assertEqual(ec2.terminated, [], "it registered after the round's listing and may be starting a job")
        self.assertEqual([i["InstanceId"] for i in keep], ["i-late"])

    def test_a_partial_runner_listing_never_counts_a_host_as_unregistered(self):
        app, ec2, *_ = load_app()
        hosts = [instance("i-neverup", COLTON, "2", 11), instance("i-ancient", COLTON, "5", 200)]
        keep = app.reap(COLTON, REPOS[COLTON], "PAT", hosts, {}, complete=False)
        self.assertEqual(ec2.terminated, ["i-ancient"], "absence from a partial listing proves nothing")
        self.assertEqual([i["InstanceId"] for i in keep], ["i-neverup"])

    def test_reaping_and_the_runner_listing_stop_at_the_repos_deadline(self):
        app, ec2, *_ = load_app()
        app.DEADLINE[0] = 0
        self.assertEqual(app.list_runners(COLTON, "PAT"), ({}, False))
        label = [{"name": "cc-games"}]
        hosts = [instance("i-neverup", COLTON, "2", 11), instance("i-ancient", COLTON, "5", 200)]
        ghost = {"i-gone": {"id": 34, "name": "i-gone", "busy": False, "status": "offline", "labels": label}}
        keep = app.reap(COLTON, REPOS[COLTON], "PAT", hosts, ghost)
        self.assertEqual(ec2.terminated, [])
        self.assertEqual(app.github.calls, [], "no GitHub request may start after the deadline")
        self.assertEqual(len(keep), 2, "hosts not reaped this round still count as live")


class Issue991Tests(unittest.TestCase):
    """Issue #991: a pool out of capacity, a queue scan that never reached a job, and nothing that said a job waited."""

    def deliver(self, app, job, labels=("self-hosted", "cc-games", "xl")):
        return app.handler({"repo": COLTON, "action": "queued", "workflow_job": {"id": job, "labels": list(labels)}}, None)

    def zone_refuses(self, ec2, subnet):
        """Every pool in `subnet` answers InsufficientInstanceCapacity."""
        real = ec2.run_instances
        def run_instances(**kw):
            if kw["NetworkInterfaces"][0]["SubnetId"] == subnet:
                ec2.attempts = getattr(ec2, "attempts", []) + [kw]
                raise Refused("InsufficientInstanceCapacity")
            return real(**kw)
        ec2.run_instances = run_instances

    @staticmethod
    def pools(attempts):
        return [(kw["InstanceType"], kw["NetworkInterfaces"][0]["SubnetId"]) for kw in attempts]

    def test_a_zone_out_of_capacity_moves_to_the_other_zone_and_the_next_launch_starts_there(self):
        app, ec2, *_ = load_app()
        self.zone_refuses(ec2, "subnet-c")
        self.assertEqual(self.deliver(app, 7)["outcome"], "launched")
        self.assertEqual(self.pools(ec2.attempts), [("c7a.16xlarge", "subnet-c"), ("c7a.16xlarge", "subnet-a")],
                         "the same type in the other zone before the next type")
        # Remembered across launches (and repos): the next launch tries us-west-1a first and needs one attempt.
        ec2.attempts = []
        self.assertEqual(self.deliver(app, 8)["outcome"], "launched")
        self.assertEqual(self.pools(ec2.attempts), [("c7a.16xlarge", "subnet-a")])
        stored = json.loads(app.fake_dynamo.state["pools/refused"]["pools"]["S"])
        self.assertEqual(set(stored), {"c7a.16xlarge@us-west-1c"})
        # Refused pools go last, not away: once us-west-1a refuses too, us-west-1c is still tried.
        ec2.refuse = {"c7a.16xlarge", "c7i.16xlarge"}
        ec2.attempts = []
        self.assertEqual(self.deliver(app, 9)["outcome"], "failed")
        self.assertEqual(self.pools(ec2.attempts), [("c7a.16xlarge", "subnet-a"), ("c7i.16xlarge", "subnet-c"),
                                                    ("c7i.16xlarge", "subnet-a"), ("c7a.16xlarge", "subnet-c")])

    def test_a_refused_type_moves_to_the_next_type_and_is_forgotten_after_ten_minutes(self):
        app, ec2, *_ = load_app()
        ec2.refuse = {"c7a.8xlarge"}
        labels = ("self-hosted", "cc-games", "l")
        self.assertEqual(self.deliver(app, 7, labels)["outcome"], "launched")
        self.assertEqual(self.pools(ec2.attempts), [("c7a.8xlarge", "subnet-c"), ("c7a.8xlarge", "subnet-a"),
                                                    ("c7i.8xlarge", "subnet-c")])
        ec2.attempts = []
        self.assertEqual(self.deliver(app, 8, labels)["outcome"], "launched")
        self.assertEqual(self.pools(ec2.attempts), [("c7i.8xlarge", "subnet-c")], "the refused type is not tried first again")
        ec2.refuse, ec2.attempts = set(), []
        app.now = lambda: NOW + timedelta(seconds=app.REFUSED_POOL_SECONDS + 1)
        self.assertEqual(self.deliver(app, 9, labels)["outcome"], "launched")
        self.assertEqual(self.pools(ec2.attempts), [("c7a.8xlarge", "subnet-c")], "after the window the usual order is back")

    # ---- the queue scan resumes where it stopped
    RUNS = 30

    def queue(self, app, created=NOW - timedelta(minutes=45)):
        """RUNS queued runs, one cc-games `s` job each, and a scan budget of one run page plus five runs' jobs."""
        app.SCAN_CALL_BUDGET = 6
        app.time = types.SimpleNamespace(monotonic=time.monotonic, time=lambda: 0)   # queued runs go first
        fake, read = app.github, []
        def github(method, path, pat, body=None):
            m = re.match(r"/repos/.+?/actions/runs\?status=(\w+)", path)
            if m:
                runs = [{"id": 1000 + n, "created_at": f"2026-09-27T10:{n:02d}:00Z"} for n in range(self.RUNS)]
                runs = runs if m.group(1) == "queued" else []
                return {"total_count": len(runs), "workflow_runs": runs[::-1]}   # newest first, as GitHub lists them
            m = re.match(r"/repos/.+?/actions/runs/(\d+)/jobs", path)
            if m:
                read.append(int(m.group(1)))
                return {"jobs": [{"id": int(m.group(1)) * 10, "status": "queued", "created_at": created.isoformat(),
                                  "labels": ["self-hosted", "cc-games", "s"]}]}
            return fake(method, path, pat, body)
        app.github = github
        return read

    def test_the_scan_resumes_where_it_stopped_and_reaches_a_job_beyond_its_budget(self):
        app, *_ = load_app()
        read = self.queue(app)
        cfg = dict(REPOS[COLTON], max=100)
        target, rounds = 1023, []   # the 24th oldest run: five rounds in, at five runs a round
        for n in range(1, 8):
            before = len(read)
            app.reconcile(COLTON, cfg, SUBNETS)
            rounds.append(read[before:])
            if target in rounds[-1]:
                break
        self.assertEqual(rounds[0], [1000, 1001, 1002, 1003, 1004], "the first round starts at the oldest run")
        self.assertEqual(rounds[1], [1005, 1006, 1007, 1008, 1009], "the next round resumes after it")
        # The bound: 2 x ceil(N / k) rounds, N runs, k a round; queued goes first in every round here, so ceil(N / k).
        self.assertLessEqual(len(rounds), math.ceil(self.RUNS / 5))
        self.assertEqual(len(rounds), 5)
        # Past the newest run the scan wraps to the oldest.
        app.reconcile(COLTON, cfg, SUBNETS)
        before = len(read)
        app.reconcile(COLTON, cfg, SUBNETS)
        self.assertEqual(read[before:], [1000, 1001, 1002, 1003, 1004])

    def test_a_wrapped_scan_still_returns_its_jobs_oldest_run_first(self):
        app, *_ = load_app()
        read = self.queue(app)
        app.fake_dynamo.state[f"scan/{COLTON}"] = {"group": {"S": f"scan/{COLTON}"},
                                                  "after": {"S": json.dumps({"queued": ["2026-09-27T10:27:00Z", 1027]})}}
        jobs = app.queued_jobs(COLTON, REPOS[COLTON], "PAT")
        self.assertEqual(read, [1028, 1029, 1000, 1001, 1002])
        self.assertEqual([j for j, _ in jobs], ["10000", "10010", "10020", "10280", "10290"])
        self.assertEqual(app.next_cursor(app.SCANNED[COLTON], set()), {"queued": ("2026-09-27T10:02:00Z", 1002)})

    def test_jobs_a_round_found_but_could_not_launch_are_read_again_before_newer_runs(self):
        app, ec2, *_ = load_app()
        read = self.queue(app)
        cfg = dict(REPOS[COLTON], max=2)
        result = app.reconcile(COLTON, cfg, SUBNETS)
        self.assertEqual(read, [1000, 1001, 1002, 1003, 1004])
        self.assertEqual(result["outcomes"], {"launched": 2, "cap": 1})
        # The cursor moves past the two runs whose jobs got hosts, and no further.
        stored = json.loads(app.fake_dynamo.state[f"scan/{COLTON}"]["after"]["S"])
        self.assertEqual(stored, {"queued": ["2026-09-27T10:01:00Z", 1001]})
        # Next round: the waiting jobs' runs come first, and the freed slot goes to the oldest of them, not a newer run.
        before, launched = len(read), len(ec2.launched)
        app.reconcile(COLTON, dict(cfg, max=3), SUBNETS)
        self.assertEqual(read[before:], [1002, 1003, 1004, 1005, 1006])
        (kw,) = ec2.launched[launched:]
        self.assertEqual({t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}["JobId"], "10020")
        # A round stopped short (deferred) or cut off before any outcome holds the cursor the same way.
        scanned = {"read": {}, "runs": {"1": ("queued", ("a", 1)), "2": ("queued", ("b", 2))},
                   "done": {"queued": [("a", 1), ("b", 2)]}, "ended": {"queued": True}}
        self.assertEqual(app.next_cursor(scanned, {"1"}), {})
        self.assertEqual(app.next_cursor(scanned, {"2"}), {"queued": ("a", 1)})
        self.assertEqual(app.next_cursor(scanned, set()), {})

    def test_a_job_that_fails_every_round_does_not_stop_the_scan(self):
        # No pool ever serves job 10010 (run 1001): 'failed' every time it is tried. The scan still reaches the 24th run
        # within the bound, ceil(30 / 5) rounds.
        app, ec2, *_ = load_app()
        read = self.queue(app)
        real = ec2.run_instances
        def run_instances(**kw):
            if {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}["JobId"] == "10010":
                raise Refused("InsufficientInstanceCapacity")
            return real(**kw)
        ec2.run_instances = run_instances
        cfg, rounds = dict(REPOS[COLTON], max=100), 0
        while 1023 not in read and rounds < 10:
            result = app.reconcile(COLTON, cfg, SUBNETS)
            rounds += 1
            if rounds == 1:
                self.assertEqual(result["outcomes"], {"launched": 4, "failed": 1})
        self.assertLessEqual(rounds, math.ceil(self.RUNS / 5))

    def test_an_error_launching_one_job_still_moves_the_cursor_past_it(self):
        app, ec2, *_ = load_app()
        read = self.queue(app)
        real = app.ensure_runner
        def ensure_runner(repo, cfg, subnets, pat, job_id, *args, **kw):
            if job_id == "10010":
                raise RuntimeError("GitHub 503")
            return real(repo, cfg, subnets, pat, job_id, *args, **kw)
        app.ensure_runner = ensure_runner
        cfg = dict(REPOS[COLTON], max=100)
        with self.assertRaises(RuntimeError):
            app.reconcile(COLTON, cfg, SUBNETS)
        # Round 1 reached 10000 (launched) and 10010 (raised); 10020 onwards were never tried and hold the cursor there.
        self.assertEqual(json.loads(app.fake_dynamo.state[f"scan/{COLTON}"]["after"]["S"]),
                         {"queued": ["2026-09-27T10:01:00Z", 1001]})
        self.assertEqual(app.reconcile(COLTON, cfg, SUBNETS)["outcomes"], {"launched": 5})
        self.assertEqual(read[5:], [1002, 1003, 1004, 1005, 1006], "the next round moved on past the run that raised")

    def test_a_round_cut_short_still_publishes_its_oldest_queued_job(self):
        for stop in ("out of time", "launch error"):
            app, ec2, *_ = load_app()
            self.queue(app)   # five cc-games jobs, queued 45 minutes ago
            real, calls = app.ensure_runner, []
            def ensure_runner(repo, *args, **kw):
                calls.append(repo)
                if len(calls) == 2:
                    raise app.OutOfTime("RunInstances") if stop == "out of time" else app.LaunchRefused("refused")
                return real(repo, *args, **kw)
            app.ensure_runner = ensure_runner
            app.config = lambda: ({COLTON: REPOS[COLTON]}, SUBNETS)
            if stop == "out of time":
                (result,) = app.handler({"reconcile": True}, None)
                self.assertEqual(result["stopped"], "no time left")
            else:
                with self.assertRaises(RuntimeError):
                    app.handler({"reconcile": True}, None)
            _, data = app.fake_cloudwatch.metrics[-1]
            oldest = {d["Dimensions"][0]["Value"]: d["Value"] for d in data if d["MetricName"] == "OldestQueuedSeconds"}
            self.assertEqual(oldest, {"cc-games": 45 * 60}, stop)
            if stop == "launch error":
                self.assertNotIn("ALL", {d["Dimensions"][0]["Value"] for d in data if d["MetricName"] == "LiveRunners"})

    def test_a_scan_that_reads_every_run_starts_from_the_oldest_next_round(self):
        app, *_ = load_app()
        self.RUNS = 3
        read = self.queue(app)
        app.fake_dynamo.state[f"scan/{COLTON}"] = {"group": {"S": f"scan/{COLTON}"},
                                                  "after": {"S": json.dumps({"queued": ["2026-09-27T10:00:00Z", 1000]})}}
        app.reconcile(COLTON, dict(REPOS[COLTON], max=100), SUBNETS)
        self.assertEqual(read, [1001, 1002, 1000])
        self.assertEqual(json.loads(app.fake_dynamo.state[f"scan/{COLTON}"]["after"]["S"]), {})

    # ---- OldestQueuedSeconds
    def test_the_oldest_queued_job_without_a_host_is_published_per_label(self):
        app, ec2, *_ = load_app()
        self.queue(app, created=NOW - timedelta(minutes=45))
        cfg = dict(REPOS[COLTON], max=0)   # at its cap: nothing launches, the jobs wait
        result = app.reconcile(COLTON, cfg, SUBNETS)
        self.assertEqual((result["label"], result["oldest_queued_s"]), ("cc-games", 45 * 60))
        # A job a live host covers does not count: the scan's five jobs all get hosts, then nothing is waiting.
        cfg["max"] = 100
        app.SCANNED.clear()
        app.fake_dynamo.state.clear()
        app.reconcile(COLTON, cfg, SUBNETS)
        app.fake_dynamo.state.clear()   # the same five runs again
        self.assertEqual(app.reconcile(COLTON, cfg, SUBNETS)["oldest_queued_s"], 0)
        # Repos sharing a label publish one series, the older job's age; one series per label.
        app.publish_counts([{"repo": DOLPHIN, "live": 0, "label": "dolphin", "oldest_queued_s": 120},
                            {"repo": "dolphin-labs-hq/dolphin-maps", "live": 0, "label": "dolphin", "oldest_queued_s": 2400},
                            {"repo": COLTON, "live": 0, "label": "cc-games", "oldest_queued_s": 0}])
        _, data = app.fake_cloudwatch.metrics[-1]
        oldest = {d["Dimensions"][0]["Value"]: (d["Value"], d["Unit"]) for d in data if d["MetricName"] == "OldestQueuedSeconds"}
        self.assertEqual(oldest, {"dolphin": (2400, "Seconds"), "cc-games": (0, "Seconds")})
        self.assertTrue(all(len(d["Dimensions"]) == 1 for d in data if d["MetricName"] == "OldestQueuedSeconds"))

    def test_a_label_whose_repo_failed_before_its_scan_publishes_no_queue_age(self):
        # #1257: from 00:28 to 01:26 on 2026-12-04 dolphin-labs' scan timed out every round, and its siblings' 0 stood for
        # the dolphin label, so queued-too-long could not see the stall.
        app, *_ = load_app()
        app.publish_counts([{"repo": DOLPHIN, "error": "TimeoutError", "label": "dolphin"},
                            {"repo": "dolphin-labs-hq/dolphin-maps", "live": 0, "label": "dolphin", "oldest_queued_s": 0},
                            {"repo": COLTON, "live": 0, "label": "cc-games", "oldest_queued_s": 0}])
        _, data = app.fake_cloudwatch.metrics[-1]
        oldest = {d["Dimensions"][0]["Value"] for d in data if d["MetricName"] == "OldestQueuedSeconds"}
        self.assertEqual(oldest, {"cc-games"})
        # A repo that failed after its scan still publishes what the scan saw.
        app.publish_counts([{"repo": DOLPHIN, "error": "TimeoutError", "label": "dolphin", "oldest_queued_s": 900},
                            {"repo": "dolphin-labs-hq/dolphin-maps", "live": 0, "label": "dolphin", "oldest_queued_s": 0}])
        _, data = app.fake_cloudwatch.metrics[-1]
        self.assertEqual([d["Value"] for d in data if d["MetricName"] == "OldestQueuedSeconds"], [900])

    def test_a_reconcile_that_raises_before_its_scan_names_its_label(self):
        app, *_ = load_app()
        cfg = app.config()[0][DOLPHIN]
        with mock.patch.object(app, "reconcile_repo", side_effect=TimeoutError("read")):
            with self.assertRaises(TimeoutError) as raised:
                app.reconcile(DOLPHIN, cfg, SUBNETS)
        self.assertEqual(raised.exception.queued, {"label": cfg["label"]})

    def test_the_stall_alarms_also_reach_the_dolphin_github_router(self):
        # #1261: they reached only cost-alerts email; dolphin-aws's router opens one issue per alarm from dolphin-alerts.
        for name in ("app_runner_reconcile_silent", "app_runner_spot_quota", "app_runner_spot_usage",
                     "app_runner_backstop_waiting", "app_runner_tick_silent", "mac_runner_down",
                     "mac_runner_flapping", "mac_runner_busy_drop"):
            block = APP_TF.split(f'resource "aws_cloudwatch_metric_alarm" "{name}"')[1].split("\n}\n")[0]
            self.assertIn("alarm_actions       = local.runner_stall_actions", block, name)
            self.assertIn("ok_actions          = local.runner_stall_actions", block, name)
        for name in ("app_runner_queued_too_long", "app_runner_queue_unread", "app_runner_poller_unlaunched"):
            block = APP_TF.split(f'resource "aws_cloudwatch_metric_alarm" "{name}"')[1].split("\n}\n")[0]
            self.assertIn('alarm_actions       = each.key == "dolphin" ? local.runner_stall_actions : [aws_sns_topic.cost_alerts.arn]', block, name)
        # An alarm outside the list cannot publish to dolphin-alerts: app_runner_lq_starved's first five notifications
        # there failed on 2026-12-22.
        listed = APP_TF.split("runner_stall_alarm_arns = ")[1].split(") : []")[0]
        alarms = re.findall(r'resource "aws_cloudwatch_metric_alarm" "(\w+)" \{(.*?)\n\}', APP_TF + FRONT_TF, re.S)
        for name in [name for name, block in alarms if "local.runner_stall_actions" in block]:
            self.assertIn(f"aws_cloudwatch_metric_alarm.{name}", listed)
        errors = APP_TF.split('resource "aws_cloudwatch_metric_alarm" "runner_app_errors"')[1].split("\n}\n")[0]
        self.assertNotIn("runner_stall_actions", errors, "the errors alarm stays on email")
        self.assertIn("runner_stall_actions = [aws_sns_topic.cost_alerts.arn, data.aws_sns_topic.dolphin_alerts.arn]", APP_TF)
        sec = (ROOT / "dolphin-security.tf").read_text()
        stmt = sec.split("dolphin_alerts_runner_statement = ")[1].split("\n}\n")[0]
        for line in ('Principal = { Service = "cloudwatch.amazonaws.com" }', 'Action    = "sns:Publish"',
                     'StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }',
                     'ArnEquals    = { "aws:SourceArn" = local.runner_stall_alarm_arns }',
                     "if length(local.runner_stall_alarm_arns) > 0"):
            self.assertIn(line, stmt)
        self.assertIn("], local.dolphin_alerts_runner_statement)", sec)

    def test_the_front_takes_two_merge_queue_runs_at_once_and_a_throttle_alarms(self):
        front = FRONT_TF.split('resource "aws_lambda_function" "runner_webhook_front" {')[1].split("\n}\n")[0]
        reserved = int(re.search(r"reserved_concurrent_executions = (\d+)", front).group(1))
        self.assertGreaterEqual(reserved, 2 * 50)
        alarm = FRONT_TF.split('resource "aws_cloudwatch_metric_alarm" "runner_webhook_front_throttles" {')[1].split("\n}\n")[0]
        for line in ('metric_name         = "Throttles"', "threshold           = 0", "evaluation_periods  = 1"):
            self.assertIn(line, alarm)

    def test_each_mac_runner_down_half_an_hour_alarms(self):
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "mac_runner_down" \{.*?\n\}', APP_TF, re.S).group()
        for line in ("for_each            = var.enable_github_runner ? toset(local.mac_runners) : toset([])",
                     'alarm_name          = "github-mac-runner-down-${each.key}"',
                     'metric_name         = "MacRunnerOnline"', "dimensions          = { Runner = each.key }",
                     'statistic           = "Maximum"', "period              = 300", "evaluation_periods  = 6",
                     "datapoints_to_alarm = 6", "threshold           = 1",
                     'comparison_operator = "LessThanThreshold"',
                     # A deregistered runner publishes nothing (#1363): missing data is the alert.
                     'treat_missing_data  = "breaching"'):
            self.assertIn(line, alarm)
        self.assertNotIn('resource "aws_cloudwatch_metric_alarm" "mac_runner_offline"', APP_TF)
        self.assertIn("[for a in aws_cloudwatch_metric_alarm.mac_runner_down : a.arn],", APP_TF)
        # It reads exactly what publish_counts writes.
        self.assertIn("data += [{'MetricName': 'MacRunnerOnline', 'Dimensions': dims, 'Value': int(online)", APP.read_text())

    def test_each_mac_runner_flapping_and_busy_drop_alarms(self):
        for res_name, alarm_prefix, metric, dta in (
            ("mac_runner_flapping", "github-mac-runner-flapping-${each.key}", "MacRunnerOfflineDrop", 3),
            ("mac_runner_busy_drop", "github-mac-runner-busy-drop-${each.key}", "MacRunnerBusyDrop", 2),
        ):
            alarm = re.search(rf'resource "aws_cloudwatch_metric_alarm" "{res_name}" \{{.*?\n\}}', APP_TF, re.S).group()
            for line in (
                "for_each            = var.enable_github_runner ? toset(local.mac_runners) : toset([])",
                f'alarm_name          = "{alarm_prefix}"',
                f'metric_name         = "{metric}"',
                "dimensions          = { Runner = each.key }",
                'statistic           = "Sum"',
                "period              = 900",
                "evaluation_periods  = 96",
                f"datapoints_to_alarm = {dta}",
                "threshold           = 1",
                'comparison_operator = "GreaterThanOrEqualToThreshold"',
                'treat_missing_data  = "notBreaching"',
            ):
                self.assertIn(line, alarm, res_name)
            self.assertIn(f"[for a in aws_cloudwatch_metric_alarm.{res_name} : a.arn],", APP_TF)
            self.assertIn(f"'MetricName': '{metric}'", APP.read_text())

    def test_the_expected_mac_runners_are_the_ones_simulator_listeners_manages(self):
        expected = re.search(r'mac_runners = \[([^\]]*)\]', APP_TF)[1]
        expected = set(re.findall(r'"([^"]+)"', expected))
        listeners = (ROOT / "scripts/simulator-listeners.sh").read_text()
        managed = set()
        for _, holders in re.findall(r'^  "([a-z-]+):([^"]+)"$', listeners, re.M):
            managed |= set(holders.split())
        self.assertEqual(expected, managed)

    def test_the_queue_unread_and_backstop_alarms(self):
        unread = re.search(r'resource "aws_cloudwatch_metric_alarm" "app_runner_queue_unread" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('metric_name         = "OldestQueuedSeconds"', unread)
        self.assertIn('statistic           = "SampleCount"', unread)
        self.assertIn('treat_missing_data  = "breaching"', unread, "an unread queue publishes nothing")
        backstop = APP_TF.split('resource "aws_cloudwatch_metric_alarm" "app_runner_backstop_waiting"')[1].split("\n}\n")[0]
        for reason in ("pool-hosts", "pool-vcpus"):
            self.assertIn(f'dimensions  = {{ Reason = "{reason}" }}', backstop)
        self.assertIn('expression  = "IF(FILL(hosts, 0) + FILL(vcpus, 0) > 0 AND FILL(waited, 0) > 900, 1, 0)"', backstop)
        self.assertIn('metric_name = "OldestQueuedSeconds"', backstop)

    def test_an_unreadable_cursor_or_pool_list_falls_back_to_the_old_order(self):
        app, ec2, *_ = load_app()
        read = self.queue(app)
        real = app.fake_dynamo.get_item
        def get_item(TableName, Key, ConsistentRead=False):
            if Key["group"]["S"].startswith(("scan/", "pools/")):
                raise Refused("ProvisionedThroughputExceededException")
            return real(TableName, Key, ConsistentRead)
        app.fake_dynamo.get_item = get_item
        app.fake_dynamo.state[f"scan/{COLTON}"] = {"group": {"S": f"scan/{COLTON}"},
                                                  "after": {"S": json.dumps({"queued": ["2026-09-27T10:27:00Z", 1027]})}}
        result = app.reconcile(COLTON, dict(REPOS[COLTON], max=100), SUBNETS)
        self.assertEqual(read, [1000, 1001, 1002, 1003, 1004], "from the oldest run, as before cursors")
        self.assertEqual(result["outcomes"], {"launched": 5})
        self.assertEqual(self.pools(ec2.attempts[:1]), [("c7a.2xlarge", "subnet-c")])

    def test_a_listed_queued_job_whose_record_says_it_is_not_queued_does_not_count(self):
        # Issue #531 the other way round: the listing still says queued after the job's ephemeral host finished it and
        # terminated. ensure_runner asks GitHub's own record ('not queued'); the metric must not publish its full age.
        app, ec2, *_ = load_app()
        fake = app.github
        self.RUNS = 1
        self.queue(app)
        done = instance("i-done", COLTON, "10000", 20, size="s")
        done["State"]["Name"] = "terminated"
        ec2.instances.append(done)
        fake.job_status[10000] = "completed"
        result = app.reconcile(COLTON, dict(REPOS[COLTON], max=100), SUBNETS)
        self.assertEqual(result["outcomes"], {"not queued": 1})
        self.assertEqual(result["oldest_queued_s"], 0)

    def test_a_job_github_lists_as_queued_while_its_own_host_runs_it_does_not_count(self):
        # Issue #531: the listing can say queued for half an hour while the job's own host runs it.
        app, ec2, *_ = load_app()
        self.RUNS = 1
        self.queue(app)
        ec2.instances.append(instance("i-own", COLTON, "10000", 2, size="s"))
        result = app.reconcile(COLTON, dict(REPOS[COLTON], max=100), SUBNETS)
        self.assertEqual(result["oldest_queued_s"], 0)

    def test_the_queued_too_long_alarm_is_per_label_on_the_runner_alarm_topic(self):
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "app_runner_queued_too_long" \{.*?\n\}', APP_TF, re.S).group()
        for line in ('for_each            = var.enable_github_runner ? toset([for c in values(local.runner_app_config) : c.label]) : toset([])',
                     'namespace           = "GitHubAppRunner"', 'metric_name         = "OldestQueuedSeconds"',
                     "dimensions          = { Label = each.key }", 'statistic           = "Maximum"',
                     "threshold           = 30 * 60", 'comparison_operator = "GreaterThanThreshold"',
                     'treat_missing_data  = "notBreaching"'):
            self.assertIn(line, alarm)
        # The topic every other app runner alarm uses.
        too_many = re.search(r'resource "aws_cloudwatch_metric_alarm" "too_many_app_runners" \{.*?\n\}', APP_TF, re.S).group()
        topic = re.search(r"alarm_actions\s+= (\[.*\])", too_many).group(1)
        self.assertEqual(topic, "[aws_sns_topic.cost_alerts.arn]")
        # The dolphin label's also reaches the GitHub router (#1261); the others stay on the runner alarm topic alone.
        self.assertIn(f'alarm_actions       = each.key == "dolphin" ? local.runner_stall_actions : {topic}', alarm)
        self.assertIn(f'ok_actions          = each.key == "dolphin" ? local.runner_stall_actions : {topic}', alarm)
        source = APP.read_text()
        self.assertIn("'MetricName': 'OldestQueuedSeconds', 'Dimensions': [{'Name': 'Label', 'Value': label}]", source)
        # Its state lives in the budget table, which the controller may already read and write, and nowhere new.
        self.assertIn('Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]\n        Resource = aws_dynamodb_table.runner_app_budget[0].arn', APP_TF)


class TickTests(unittest.TestCase):
    """The one-minute tick (app_runner.py tick()): launches for queued jobs with no webhook at all. On 2026-12-04
    (ejc3/aws #1250) deliveries waited up to 299 s in this serialized function's queue and up to 46 in ten minutes were
    dropped, while the reconcile launched 0 to 4 dolphin-labs hosts a round."""

    LABELS = ["self-hosted", "dolphin", "l"]

    def tick(self, app):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = app.handler({"tick": True}, None)
        return result, out.getvalue()

    def launched_jobs(self, ec2):
        return [{t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}["JobId"] for kw in ec2.launched]

    def metric(self, app, name, label):
        values = [d["Value"] for _, data in app.fake_cloudwatch.metrics for d in data
                  if d["MetricName"] == name and d["Dimensions"] == [{"Name": "Label", "Value": label}]]
        return values[-1] if values else None

    def queued_run(self, app, run=5, jobs=(51,), repo=DOLPHIN, labels=None):
        app.github.runs[(repo, "queued")] = app.github.runs.get((repo, "queued"), []) + [run]
        app.github.jobs[run] = [{"id": j, "status": "queued", "labels": list(labels or self.LABELS),
                                 "created_at": (NOW - timedelta(minutes=10)).isoformat()} for j in jobs]

    def test_a_job_whose_webhook_never_arrives_gets_its_runner_from_the_tick(self):
        app, ec2, *_ = load_app()
        self.queued_run(app)   # GitHub queued job 51; no workflow_job delivery ever reaches the controller
        result, log = self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["51"])
        tags = {t["Key"]: t["Value"] for t in ec2.launched[0]["TagSpecifications"][0]["Tags"]}
        self.assertEqual((tags["Repo"], tags["Size"]), (DOLPHIN, "l"))
        self.assertEqual(result["launched"], {"dolphin": 1})
        self.assertEqual(self.metric(app, "PollerLaunched", "dolphin"), 1)
        for label in ("dolphin", "cc-games", "imagine"):   # every label, every tick: a silent tick is a failing one
            self.assertEqual(self.metric(app, "PollerQueuedUnlaunched", label), 0, label)
        self.assertIn(f"{DOLPHIN}: tick {{'launched': 1}}", log)

    def test_a_job_the_webhook_already_launched_for_is_not_launched_again(self):
        app, ec2, *_ = load_app()
        self.queued_run(app)
        delivered = app.handler({"repo": DOLPHIN, "action": "queued", "workflow_job": {"id": 51, "labels": self.LABELS}}, None)
        self.assertEqual(delivered["outcome"], "launched")
        result, _ = self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["51"], "the tick must find the webhook's host (its JobId tag or claim)")
        self.assertEqual(result["launched"], {})
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched", "dolphin"), 0)
        # And the other way round: a late delivery after the tick launches nothing.
        app2, ec2b, *_ = load_app()
        self.queued_run(app2)
        self.tick(app2)
        late = app2.handler({"repo": DOLPHIN, "action": "queued", "workflow_job": {"id": 51, "labels": self.LABELS}}, None)
        self.assertEqual(late["outcome"], "exists")
        self.assertEqual(self.launched_jobs(ec2b), ["51"])

    def test_the_tick_launches_what_the_reconcile_left_waiting_in_a_run_already_in_progress(self):
        # The tick lists only queued runs; a queued job of a run already in progress (a later stage of a workflow) reaches
        # it through what the last reconcile found and could not launch for (save_waiting).
        app, ec2, *_ = load_app()
        hosts = [instance(f"i-{n}", COLTON, str(100 + n), 1) for n in range(3)]
        ec2.instances += hosts
        app.github.runs[(COLTON, "in_progress")] = [1]
        app.github.jobs[1] = [{"id": 11, "status": "queued", "labels": ["self-hosted", "cc-games", "xl"]}]
        with contextlib.redirect_stdout(io.StringIO()):
            app.handler({"reconcile": True}, None)
        self.assertEqual(ec2.launched, [], "colton-games is at its cap of 3")
        self.assertIn(f"queue/{COLTON}", app.fake_dynamo.state)
        for host in hosts:
            host["State"]["Name"] = "terminated"   # their jobs ended; the room is back before the next reconcile
        result, _ = self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["11"])
        self.assertEqual(result["launched"], {"cc-games": 1})

    def test_a_stale_waiting_list_is_not_used(self):
        app, ec2, *_ = load_app()
        app.fake_dynamo.state[f"queue/{COLTON}"] = {
            "group": {"S": f"queue/{COLTON}"}, "at": {"N": str(int(NOW.timestamp()) - 600)},
            "jobs": {"S": json.dumps({"11": ["xl", int(NOW.timestamp()) - 900]})}}
        self.tick(app)
        self.assertEqual(ec2.launched, [], "a list older than WAITING_MAX_AGE may name jobs long since run")

    def test_the_tick_waits_at_a_cap_and_says_so(self):
        app, ec2, *_ = load_app()
        ec2.instances += [instance(f"i-{n}", COLTON, str(100 + n), 1) for n in range(3)]
        self.queued_run(app, run=7, jobs=(71, 72), repo=COLTON, labels=["self-hosted", "cc-games", "s"])
        result, log = self.tick(app)
        self.assertEqual(ec2.launched, [])
        # Waiting at the cap is the cap working: not counted, so a burst at its ceiling does not page.
        self.assertEqual(result["unlaunched"], {})
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched", "cc-games"), 0)
        self.assertIn("CoderColton/colton-games: at its cap of 3 runners; job ", log)
        self.assertIn("CoderColton/colton-games: tick {'cap': 2}", log, "the second waits behind the first, at the cap")

    def test_the_tick_bounds_the_github_calls_it_spends_finding_jobs(self):
        app, ec2, *_ = load_app()
        for run in range(100, 150):   # 50 queued runs, none with our labels
            self.queued_run(app, run=run, jobs=(run * 10,), labels=["ubuntu-latest"])
        fake = app.github
        def counted(*args, **kwargs):   # as the real github() counts every request it makes
            app.GITHUB_CALLS[0] += 1
            return fake(*args, **kwargs)
        app.github = counted
        result, log = self.tick(app)
        listing = [c for c in fake.calls if c[1].startswith(f"/repos/{DOLPHIN}/actions/runs")]
        self.assertEqual(len(listing), app.TICK_CALL_BUDGET, "one list of queued runs, then one call per run until the budget")
        self.assertEqual(result["calls"][DOLPHIN], len([c for c in fake.calls if f"/repos/{DOLPHIN}/" in c[1]]))
        self.assertIn(f"{DOLPHIN}: tick stopped listing queued runs at its budget", log)
        published = [d for _, data in app.fake_cloudwatch.metrics for d in data if d["MetricName"] == "PollerGitHubCalls"
                     and d["Dimensions"] == [{"Name": "Repo", "Value": DOLPHIN}]]
        self.assertEqual([d["Value"] for d in published], [app.TICK_CALL_BUDGET])
        # Its queue was not read to the end, so no 0 says it is empty (Codex, #1252); the other labels' are.
        self.assertIsNone(self.metric(app, "PollerQueuedUnlaunched", "dolphin"))
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched", "cc-games"), 0)
        self.assertIn("tick did not finish reading the queues of dolphin", log)

    def test_a_slow_find_still_leaves_time_to_launch(self):
        # Codex on #1252: with one window for both, a find that used its share left under LAUNCH_ATTEMPT_SECONDS and
        # out_of_time(LAUNCH_ATTEMPT_SECONDS) refused every launch. Each GitHub call here takes a second.
        app, ec2, *_ = load_app()
        for run in range(100, 140):
            self.queued_run(app, run=run, jobs=(run * 10,), labels=["ubuntu-latest"])
        self.queued_run(app, run=99, jobs=(51,))   # the oldest run, with our job
        clock = [1000.0]
        fake = app.github
        def slow(method, path, pat, body=None):
            clock[0] += 1.0
            return fake(method, path, pat, body)
        app.github = slow
        with mock.patch.object(app.time, "monotonic", side_effect=lambda: clock[0]):
            result, log = self.tick(app)
        self.assertIn(f"{DOLPHIN}: tick stopped", log, "its find ran out of time with runs left to read")
        self.assertEqual(self.launched_jobs(ec2), ["51"])

    def test_jobs_whose_hosts_are_still_booting_take_none_of_the_launch_window(self):
        # dolphin-labs #6992 (2026-12-19): in a burst, most queued jobs already have a host from their delivery, still
        # booting, and GitHub lists them as queued until it registers. Taking each through deliver() cost a GitHub call
        # or more, so the 8-second launch window ran out on them, at most 2 jobs a tick launched, and every job behind
        # was counted in PollerQueuedUnlaunched whether it had a host or not: the alarm went red 9 times that day.
        # Each GitHub call here takes a second.
        app, ec2, *_ = load_app()
        roomy = dict(REPOS, **{DOLPHIN: dict(REPOS[DOLPHIN], max=100)})   # the pool's cap is not what this is about
        patch = mock.patch.dict(os.environ, {"REPOS": json.dumps(roomy)})
        patch.start()
        self.addCleanup(patch.stop)
        covered = list(range(51, 61))
        self.queued_run(app, run=5, jobs=covered)   # created ten minutes ago, so ahead of 61 in the tick's order
        ec2.instances += [instance(f"i-{j}", DOLPHIN, str(j), 1, size="l") for j in covered]
        app.github.runs[(DOLPHIN, "queued")].append(6)
        app.github.jobs[6] = [{"id": 61, "status": "queued", "labels": list(self.LABELS),
                               "created_at": (NOW - timedelta(minutes=1)).isoformat()}]
        clock = [1000.0]
        fake = app.github
        def slow(method, path, pat, body=None):
            clock[0] += 1.0
            return fake(method, path, pat, body)
        app.github = slow
        # time=0 fixes the repos' turn order (rotated by the minute), so dolphin-labs' queue is read to the end.
        app.time = types.SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 0)
        result, log = self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["61"], "the one job with no host is launched for")
        self.assertEqual(result["unlaunched"], {})
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched", "dolphin"), 0)
        self.assertIn(f"{DOLPHIN}: tick {{'exists': 10, 'launched': 1}}", log)
        job_reads = [c for c in fake.calls if re.search(r"/actions/jobs/(5[1-9]|60)$", c[1])]
        self.assertEqual(job_reads, [], "a job with a live host is settled from one listing, not a call per job")

    def test_a_job_whose_host_has_gone_is_still_launched_for(self):
        # Only a live host covers a job: one that has terminated (its job cancelled, AWS took it) does not.
        app, ec2, *_ = load_app()
        self.queued_run(app, run=5, jobs=(51,))
        gone = instance("i-gone", DOLPHIN, "51", 5, size="l")
        gone["State"]["Name"] = "terminated"
        ec2.instances.append(gone)
        result, _ = self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["51"])
        self.assertEqual(result["launched"], {"dolphin": 1})

    def test_a_run_whose_job_list_was_cut_short_leaves_the_queue_unread(self):
        # Codex on #1252: the last run's jobs ran past the call budget on their second page; every run had been listed,
        # but not every job, so no 0 may say the label's queue is empty.
        app, *_ = load_app()
        self.queued_run(app, run=5, jobs=range(1000, 1101), labels=["ubuntu-latest"])   # 101 jobs: two pages
        fake = app.github
        def paged(method, path, pat, body=None):
            answer = fake(method, path, pat, body)
            m = re.search(r"/runs/5/jobs.*page=(\d+)", path)
            if m:
                page = int(m.group(1))
                answer = {"jobs": answer["jobs"][(page - 1) * 100:page * 100]}
            return answer
        app.github = paged
        complete = [None]
        with mock.patch.object(app, "TICK_CALL_BUDGET", 2), contextlib.redirect_stdout(io.StringIO()):
            app.tick_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT", complete)
        self.assertFalse(complete[0])
        complete = [None]
        with contextlib.redirect_stdout(io.StringIO()):
            app.tick_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT", complete)
        self.assertTrue(complete[0], "with the budget for both pages, it was read to the end")

    def test_the_tick_reads_the_oldest_queued_runs_first(self):
        # GitHub lists newest first; with a backlog past the call budget the oldest runs must be the ones reached.
        app, ec2, *_ = load_app()
        for run in range(149, 99, -1):   # newest first, as GitHub answers
            self.queued_run(app, run=run, jobs=(run * 10,), labels=["ubuntu-latest"])
        self.tick(app)
        jobs = [c[1] for c in app.github.calls if re.search(rf"/repos/{DOLPHIN}/actions/runs/\d+/jobs", c[1])]
        self.assertEqual(jobs[0].split("/")[-2], "100", "the oldest queued run first")

    def test_what_the_tick_found_before_its_time_ran_out_is_kept(self):
        app, *_ = load_app()
        self.queued_run(app, run=5, jobs=(51,))
        self.queued_run(app, run=6, jobs=(61,))
        fake = app.github
        def slow(method, path, pat, body=None):
            if "/runs/6/jobs" in path:
                raise app.OutOfTime("GitHub")
            return fake(method, path, pat, body)
        app.github = slow
        complete = [None]
        with contextlib.redirect_stdout(io.StringIO()):
            found = app.tick_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT", complete)
        self.assertEqual(set(found), {"51"})
        self.assertFalse(complete[0])

    def quiet_run(self, app, run, read_ago):
        """A queued run of DOLPHIN's that the tick read before, `read_ago` seconds since, with nothing of ours in it."""
        app.github.runs.setdefault((DOLPHIN, "queued"), []).append(run)
        app.github.jobs[run] = [{"id": run * 10, "status": "queued", "labels": ["self-hosted", "macOS"]}]
        stored = app.fake_dynamo.state.get(f"quiet/{DOLPHIN}", {"runs": {"S": "{}"}})
        runs = {**json.loads(stored["runs"]["S"]), str(run): [None, *[int(NOW.timestamp()) - read_ago] * 2]}
        app.fake_dynamo.state[f"quiet/{DOLPHIN}"] = {"group": {"S": f"quiet/{DOLPHIN}"}, "runs": {"S": json.dumps(runs)}}

    def test_a_quiet_run_that_cannot_be_read_again_costs_the_repo_nothing(self):
        app, ec2, *_ = load_app()
        self.queued_run(app, run=5, jobs=(51,))
        self.quiet_run(app, 4, read_ago=3600)
        fake = app.github
        def failing(method, path, pat, body=None):
            if "/runs/4/jobs" in path:
                raise urllib.error.HTTPError(path, 502, "bad gateway", {}, None)
            return fake(method, path, pat, body)
        app.github = failing
        self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["51"])
        _, read, tried = json.loads(app.fake_dynamo.state[f"quiet/{DOLPHIN}"]["runs"]["S"])["4"]
        self.assertEqual((read, tried), (int(NOW.timestamp()) - 3600, int(NOW.timestamp())), "to the back of the line")
        complete = [None]
        with contextlib.redirect_stdout(io.StringIO()):
            app.tick_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT", complete)
        self.assertFalse(complete[0], "it is still unread")

    def test_a_queue_with_a_quiet_run_long_unread_was_not_read_to_the_end(self):
        app, *_ = load_app()
        for run in range(1, 10):
            self.quiet_run(app, run, read_ago=3600)
        complete = [False]
        with contextlib.redirect_stdout(io.StringIO()):
            app.tick_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT", complete)
            self.assertFalse(complete[0], "3 of the 9 have waited for their turn for an hour")
            app.tick_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT", complete)
        self.assertTrue(complete[0])

    def quiet_after(self, app, jobs, **run):
        """The stored quiet runs after a tick that found run 6, a day old unless `run` says otherwise, with these jobs."""
        day_ago = (NOW - timedelta(days=1)).isoformat()
        fake, listed = app.github, {"id": 6, "created_at": day_ago, "updated_at": day_ago, **run}
        def github(method, path, pat, body=None):
            if "/runs?status=queued" in path:
                return {"total_count": 1, "workflow_runs": [listed]}
            if "/runs/6/jobs" in path:
                if "page=2" in path:
                    raise app.OutOfTime("GitHub")
                return {"total_count": len(jobs), "jobs": jobs}
            return fake(method, path, pat, body)
        app.github = github
        with contextlib.redirect_stdout(io.StringIO()):
            app.tick_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT", [False])
        return json.loads(app.fake_dynamo.state.get(f"quiet/{DOLPHIN}", {"runs": {"S": "{}"}})["runs"]["S"])

    def test_a_rerun_of_an_old_run_does_not_rest(self):
        mac = [{"id": 61, "status": "queued", "labels": ["self-hosted", "macOS"]}]
        self.assertEqual(list(self.quiet_after(load_app()[0], mac)), ["6"])
        started = (NOW - timedelta(minutes=2)).isoformat()
        self.assertEqual(self.quiet_after(load_app()[0], mac, run_started_at=started), {})
        app = load_app()[0]   # nor when it rested before the re-run
        self.assertEqual(list(self.quiet_after(app, mac)), ["6"])
        self.assertEqual(self.quiet_after(app, mac, run_started_at=started, updated_at=started), {})

    def test_a_quiet_run_seen_with_a_job_of_ours_stops_resting_though_its_list_was_not_read_to_the_end(self):
        app, *_ = load_app()
        mac = [{"id": 100 + n, "status": "queued", "labels": ["self-hosted", "macOS"]} for n in range(99)]
        self.assertEqual(list(self.quiet_after(app, mac)), ["6"])
        self.assertEqual(self.quiet_after(app, [{"id": 61, "status": "queued", "labels": self.LABELS}, *mac]), {})

    def test_a_failed_read_of_the_quiet_runs_does_not_erase_them(self):
        app, *_ = load_app()
        for run in range(1, 5):
            self.quiet_run(app, run, read_ago=60)
        before = json.dumps(app.fake_dynamo.state[f"quiet/{DOLPHIN}"])
        get = app.fake_dynamo.get_item
        def failing(**kw):
            if kw["Key"].get("group", {}).get("S", "").startswith("quiet/"):
                raise RuntimeError("throttled")
            return get(**kw)
        app.fake_dynamo.get_item = failing
        self.tick(app)
        self.assertEqual(json.dumps(app.fake_dynamo.state[f"quiet/{DOLPHIN}"]), before)

    def test_a_run_whose_job_is_on_our_host_is_not_quiet_whatever_its_labels(self):
        app, *_ = load_app()
        app.github.runs[(DOLPHIN, "in_progress")] = [6]
        app.github.jobs[6] = [{"id": 61, "status": "in_progress", "runner_name": "i-0abc", "labels": ["self-hosted", "dolphin"]}]
        for _ in range(2):
            running_on = {}
            with contextlib.redirect_stdout(io.StringIO()):
                app.tick_jobs(DOLPHIN, app.config()[0][DOLPHIN], "PAT", [False], running_on)
            self.assertEqual(running_on, {"i-0abc": "61"})

    def test_a_job_whose_launch_raises_neither_stops_its_repo_nor_is_saved_for_the_tick(self):
        app, ec2, *_ = load_app()
        self.queued_run(app, run=5, jobs=(51, 52))
        app.github.job_status[51] = 500   # its own record fails; job 52 must still launch
        with self.assertRaises(RuntimeError):
            self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["52"])
        self.assertNotIn("error", app.WAITING_OUTCOMES, "a job that raised would raise again at the head of every tick")

    def test_an_ec2_refusal_stops_the_repo_for_this_tick(self):
        # The region's spot quota (or an authorization) refuses every launch of the repo the same way.
        app, ec2, *_ = load_app()
        self.queued_run(app, run=5, jobs=(51, 52))
        ec2.refuse_code = "MaxSpotInstanceCountExceeded"
        with self.assertRaises(RuntimeError), contextlib.redirect_stdout(io.StringIO()) as out:
            app.handler({"tick": True}, None)
        self.assertEqual(len(ec2.attempts), 1)
        self.assertIn(f"{DOLPHIN}: tick {{'error': 1, 'not reached': 1}}", out.getvalue())

    def test_the_tick_drops_what_it_handled_from_the_waiting_list(self):
        # Only jobs GitHub confirms are no longer queued leave the waiting list (#1435): a launched job stays so if
        # its host is taken by a sibling job (#1438, #1433) or dies, the next tick launches again; while its host is
        # still booting unbusy, tick_covered() skips deliver() at zero GitHub call cost.
        app, ec2, *_ = load_app()
        at = int(NOW.timestamp()) - 30
        app.fake_dynamo.state[f"queue/{COLTON}"] = {
            "group": {"S": f"queue/{COLTON}"}, "at": {"N": str(at)},
            "jobs": {"S": json.dumps({"11": ["xl", at - 60], "12": ["xl", at - 50]})}}
        app.github.job_status[12] = "in_progress"   # its host already has it
        self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["11"])
        item = app.fake_dynamo.state[f"queue/{COLTON}"]
        self.assertEqual(set(json.loads(item["jobs"]["S"])), {"11"}, "12 dropped (no longer queued); 11 kept until started")
        self.assertEqual(item["at"]["N"], str(at), "the list keeps its age")

    def test_the_tick_scans_in_progress_runs_and_relaunches_a_job_whose_host_was_taken_by_another(self):
        # #1435 / #1438 / #1433: a queued lq/s job in an in_progress run whose host was taken by another job (same
        # repo or sibling repo) must not be falsely treated as covered by tick_covered(); tick launches a replacement.
        app, ec2, *_ = load_app()
        app.github.runs[(DOLPHIN, "in_progress")] = [10]
        app.github.jobs[10] = [
            {"id": 51, "status": "queued", "labels": ["self-hosted", "dolphin", "lq"],
             "created_at": (NOW - timedelta(minutes=8)).isoformat()},
            {"id": 52, "status": "in_progress", "runner_name": "i-stolen",
             "labels": ["self-hosted", "dolphin", "lq"]},
        ]
        ec2.instances.append(instance("i-stolen", DOLPHIN, "51", 4, size="lq"))
        result, log = self.tick(app)
        self.assertEqual(self.launched_jobs(ec2), ["51"], log)
        self.assertEqual(result["launched"], {"dolphin": 1})
        # Conversely, if a host is running its OWN job (#531 stale listing), it still covers it and launches nothing.
        app2, ec2_2, *_ = load_app()
        app2.github.runs[(DOLPHIN, "in_progress")] = [11]
        app2.github.jobs[11] = [
            {"id": 61, "status": "queued", "labels": ["self-hosted", "dolphin", "lq"],
             "created_at": (NOW - timedelta(minutes=3)).isoformat()},
            {"id": 61, "status": "in_progress", "runner_name": "i-own",
             "labels": ["self-hosted", "dolphin", "lq"]},
        ]
        ec2_2.instances.append(instance("i-own", DOLPHIN, "61", 2, size="lq"))
        result2, log2 = self.tick(app2)
        self.assertEqual(self.launched_jobs(ec2_2), [], log2)
        self.assertEqual(result2["launched"], {})

    def test_save_waiting_keeps_priority_sizes_ahead_of_older_normal_jobs(self):
        app, *_ = load_app()
        with mock.patch.object(app, "WAITING_MAX_JOBS", 2):
            app.save_waiting(DOLPHIN, {"1": ("s", 900.0), "2": ("l", 800.0), "3": ("lq", 60.0), "4": ("lp", 30.0)})
        stored = json.loads(app.fake_dynamo.state[f"queue/{DOLPHIN}"]["jobs"]["S"])
        self.assertEqual(set(stored), {"3", "4"}, "priority sizes lp and lq stay ahead of older normal jobs")

    def test_uncapped_lq_starvation_metric_and_alarm(self):
        # #1435 req 3: publish OldestUncappedLqQueuedSeconds when an lq job waits uncovered while under cap, 0 at cap.
        app, ec2, *_ = load_app()
        app.github.runs[(DOLPHIN, "queued")] = [1]
        app.github.jobs[1] = [{"id": 91, "status": "queued", "labels": ["self-hosted", "dolphin", "lq"],
                               "created_at": (NOW - timedelta(minutes=7)).isoformat()}]
        # Pool under cap, but every pool refused capacity -> job 91 stays uncovered while uncapped.
        ec2.refuse_code = "InsufficientInstanceCapacity"
        with contextlib.redirect_stdout(io.StringIO()):
            app.handler({"reconcile": True}, None)
        lq_age = self.metric(app, "OldestUncappedLqQueuedSeconds", "dolphin")
        self.assertIsNotNone(lq_age)
        self.assertGreaterEqual(lq_age, 420)
        # When the pool is AT its cap, OldestUncappedLqQueuedSeconds reports 0.
        app2, ec2_2, *_ = load_app()
        ec2_2.instances += [instance(f"i-{n}", DOLPHIN, str(200 + n), 2, size="l") for n in range(10)]
        app2.github.runs[(DOLPHIN, "queued")] = [2]
        app2.github.jobs[2] = [{"id": 92, "status": "queued", "labels": ["self-hosted", "dolphin", "lq"],
                                "created_at": (NOW - timedelta(minutes=7)).isoformat()}]
        with contextlib.redirect_stdout(io.StringIO()):
            app2.handler({"reconcile": True}, None)
        self.assertEqual(self.metric(app2, "OldestUncappedLqQueuedSeconds", "dolphin"), 0)
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "app_runner_lq_starved" \{.*?\n\}', APP_TF, re.S)
        self.assertIsNotNone(alarm)
        self.assertIn('metric_name         = "OldestUncappedLqQueuedSeconds"', alarm.group())
        self.assertIn("threshold           = 5 * 60", alarm.group())

    def test_the_tick_takes_the_priority_sizes_and_then_the_oldest_jobs_first_across_repos(self):
        app, *_ = load_app()
        pending = [(COLTON, "3", "s", 300), (DOLPHIN, "2", "l", 200), (DOLPHIN, "4", "lq", 400), (IMAGINE, "1", "s", 100)]
        self.assertEqual([j for _, j, _, _ in sorted(pending, key=app.tick_order)], ["4", "1", "2", "3"])

    def test_the_tick_runs_every_minute_and_its_alarms_watch_it(self):
        rule = re.search(r'resource "aws_cloudwatch_event_rule" "runner_app_tick" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('schedule_expression = "rate(1 minute)"', rule)
        target = re.search(r'resource "aws_cloudwatch_event_target" "runner_app_tick" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("input = jsonencode({ tick = true })", target)
        self.assertIn("arn   = aws_lambda_function.runner_app_reconcile[0].arn", target, "runs off deliveries' slot (#1258)")
        permission = re.search(r'resource "aws_lambda_permission" "runner_app_tick" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("source_arn    = aws_cloudwatch_event_rule.runner_app_tick[0].arn", permission)
        self.assertIn("function_name = aws_lambda_function.runner_app_reconcile[0].function_name", permission)
        reconcile_fn = re.search(r'resource "aws_lambda_function" "runner_app_reconcile" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("reserved_concurrent_executions = 1", reconcile_fn)
        reconcile_target = re.search(r'resource "aws_cloudwatch_event_target" "runner_app_reconcile" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("arn   = aws_lambda_function.runner_app_reconcile[0].arn", reconcile_target)
        drops = re.search(r'resource "aws_cloudwatch_metric_alarm" "runner_app_delivery_drops" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('metric_name         = "AsyncEventsDropped"', drops)
        self.assertIn("evaluation_periods  = 3", drops)
        self.assertIn("datapoints_to_alarm = 3", drops)
        policy = re.search(r'resource "aws_iam_role_policy" "runner_app_lambda" \{.*?\n\}', APP_TF, re.S).group()
        own_logs = re.search(r'Sid\s*=\s*"OwnLogs".*?\n      \}', policy, re.S).group()
        for suffix in ("", ":*"):
            self.assertIn(f"log-group:/aws/lambda/github-app-runner{suffix}\"", own_logs)
            self.assertIn(f"log-group:/aws/lambda/github-app-runner-reconcile{suffix}\"", own_logs)

    def test_production_lane_claim_serializes_concurrent_delivery_and_reconcile(self):
        app, ec2, dynamo, *_ = load_app()
        cfg = {
            **REPOS[DOLPHIN],
            "org_group": 1,
            "prod_group": 2,
            "sizes": {**REPOS[DOLPHIN]["sizes"], app.PROD_SIZE: ["c7a.8xlarge"]},
            "vcpus": {**REPOS[DOLPHIN]["vcpus"], app.PROD_SIZE: 32},
        }
        app.config = lambda: ({DOLPHIN: cfg}, [{"subnet_id": "subnet-a", "availability_zone": "az-a"}])
        app.queued_job = lambda *a, **k: {"id": 91, "run_id": 77, "name": app.PROD_JOB, "labels": ["self-hosted", "dolphin", app.PROD_SIZE]}
        app.production_job = lambda *a, **k: True
        app.org_pool_token = lambda *a, **k: "org-tok"
        app.org_jit_config = lambda *a, **k: ("jit", app.now() + app.BOOT_GRACE)
        # An active PROD_LANE_CLAIM held by the other Lambda blocks a second production launch
        # without counting as a phantom host in active_claims().
        lane = app.claim(DOLPHIN, app.PROD_LANE_CLAIM, None, production=True)
        self.assertIsNotNone(lane)
        self.assertEqual(app.active_claims(DOLPHIN), {})
        outcome, _ = app.ensure_runner(DOLPHIN, cfg, [{"subnet_id": "subnet-a", "availability_zone": "az-a"}], "pat", "91", app.PROD_SIZE, [])
        self.assertEqual(outcome, "production lane busy")
        self.assertEqual(ec2.launched, [])
        # Once released, the launch succeeds and releases PROD_LANE_CLAIM while keeping job 91's prod- claim.
        app.release(DOLPHIN, app.PROD_LANE_CLAIM, lane)
        outcome, _ = app.ensure_runner(DOLPHIN, cfg, [{"subnet_id": "subnet-a", "availability_zone": "az-a"}], "pat", "91", app.PROD_SIZE, [])
        self.assertEqual(outcome, "launched")
        self.assertEqual(len(ec2.launched), 1)
        self.assertNotIn((DOLPHIN, app.PROD_LANE_CLAIM), app.dynamodb.items)
        self.assertIn("91", app.active_claims(DOLPHIN))
        unlaunched = re.search(r'resource "aws_cloudwatch_metric_alarm" "app_runner_poller_unlaunched" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('metric_name         = "PollerQueuedUnlaunched"', unlaunched)
        # An unread queue publishes no 0, and a busy dolphin-labs queue is never read to the end in the tick's share, so a
        # missing point must not fire it; the heartbeat's own alarm sees a tick that stopped.
        self.assertIn('treat_missing_data  = "notBreaching"', unlaunched)
        silent = re.search(r'resource "aws_cloudwatch_metric_alarm" "app_runner_tick_silent" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('metric_name         = "PollerTicks"', silent)
        self.assertIn('treat_missing_data  = "breaching"', silent, "a tick that stops running must fire it")

    def test_every_tick_publishes_its_heartbeat(self):
        app, *_ = load_app()
        self.tick(app)
        beats = [d for _, data in app.fake_cloudwatch.metrics for d in data if d["MetricName"] == "PollerTicks"]
        self.assertEqual(beats, [{"MetricName": "PollerTicks", "Value": 1, "Unit": "Count"}])


class OpenJobsTests(unittest.TestCase):
    """The list of open jobs (app_runner.py, "open jobs"): what each event, the sweep and the reconcile do with it."""
    T0 = int(NOW.timestamp())

    def app(self, max_hosts=3, org=False):
        app, ec2, ssm, _ = load_app()
        app.fake_dynamo.switch = None   # as deployed: no item, so the list decides
        os.environ["AWS_LAMBDA_FUNCTION_NAME"] = "github-app-runner"
        repos = json.loads(json.dumps(REPOS))
        repos[DOLPHIN]["max"] = max_hosts
        patcher = mock.patch.dict(os.environ, {"REPOS": json.dumps(repos)})
        patcher.start()
        self.addCleanup(patcher.stop)
        app.time = types.SimpleNamespace(monotonic=lambda: 0.0, time=lambda: NOW.timestamp(), sleep=lambda s: None)
        return app, ec2

    def entry(self, app, job, age=100, size="l", repo=DOLPHIN, **fields):
        e = {**app.new_entry(repo, job, size, self.T0 - age), **fields}
        self.assertTrue(app.save_entry(e, new=True))
        return e

    def jobs(self, app):
        return {key[1].rpartition("#")[2]: item for key, item in app.fake_dynamo.items.items()
                if key[0] == "__open__" and not key[1].startswith(("ran#", "full#")) and "ended" not in item}

    def host(self, ec2, iid, job, age_min=2, size="l", repo=DOLPHIN):
        ec2.instances.append(instance(iid, repo, str(job), age_min, size=size))

    def queued(self, app, job, labels=("self-hosted", "dolphin", "l")):
        return app.handler({"repo": DOLPHIN, "action": "queued", "workflow_job": {"id": job, "run_id": 5, "labels": list(labels)}}, None)

    def started(self, app, job, host):
        app.github.job_status[job], app.github.job_details[job] = "in_progress", {"runner_name": host}
        return app.handler({"repo": DOLPHIN, "action": "in_progress", "workflow_job": {"id": job, "run_id": 5, "runner_name": host}}, None)

    def sweep(self, app):
        app.fake_lambda.calls.clear()
        app.handler({"sweep": True}, None)
        events = [json.loads(c["Payload"]) for c in app.fake_lambda.calls]
        self.assertTrue(all(c["InvocationType"] == "Event" and c["FunctionName"] == "github-app-runner" for c in app.fake_lambda.calls))
        return [e["job"]["id"] for e in events], events

    def metric(self, app, name, label="dolphin"):
        return [d["Value"] for _, data in app.fake_cloudwatch.metrics for d in data
                if d["MetricName"] == name and d.get("Dimensions", [{"Value": label}])[0]["Value"] == label]

    # ---- the list
    def test_a_queued_job_goes_on_the_list_and_its_start_takes_it_off(self):
        app, ec2 = self.app()
        self.queued(app, 7)
        self.assertEqual(len(ec2.launched), 1)
        self.assertEqual(self.jobs(app)["7"]["tries"], {"S": "1"})
        host = ec2.instances[0]["InstanceId"]
        self.started(app, 7, host)
        self.assertEqual(self.jobs(app), {})
        self.assertEqual(app.fake_dynamo.items["__open__", "ran#" + host]["by"], {"S": "7"})
        self.assertEqual(len(ec2.launched), 1)

    def test_a_job_that_waits_at_the_cap_stays_on_the_list_and_may_be_tried_at_once(self):
        app, ec2 = self.app(max_hosts=1)
        self.host(ec2, "i-1", 1)
        self.assertEqual(self.queued(app, 7)["outcome"], "cap")
        self.assertEqual(self.jobs(app)["7"]["sent"], {"S": "0"})

    def test_the_events_may_come_in_the_wrong_order_or_twice(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        self.started(app, 7, "i-1")
        self.assertEqual(app.handler({"repo": DOLPHIN, "action": "queued", "workflow_job": {
            "id": 7, "run_id": 5, "labels": ["self-hosted", "dolphin", "l"]}}, None), {"ignored": "no longer queued"})
        self.started(app, 7, "i-1")
        self.assertEqual((self.jobs(app), ec2.launched), ({}, []))

    # ---- a machine that another job took
    def test_a_job_whose_machine_was_taken_gets_one_more_and_only_one(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        self.entry(app, 7, tries=3, sent=self.T0 - 120)
        self.started(app, 8, "i-1")
        self.assertEqual(len(ec2.launched), 1)
        self.assertEqual(self.jobs(app)["7"]["tries"], {"S": "1"}, "its earlier tries do not count against it")
        self.started(app, 8, "i-1")   # the event again
        self.assertEqual(len(ec2.launched), 1)
        self.assertEqual(self.sweep(app)[0], [])

    def test_no_machine_is_launched_when_the_taker_s_own_is_on_its_way(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        self.host(ec2, "i-2", 8)
        self.entry(app, 7), self.entry(app, 8)
        self.started(app, 8, "i-1")
        self.assertEqual(ec2.launched, [])
        self.assertEqual(self.sweep(app)[0], [], "job 7 gets i-2")
        self.assertEqual(list(self.jobs(app)), ["7"])

    def test_a_machine_of_another_size_does_not_count(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        self.host(ec2, "i-2", 9, size="s")
        self.entry(app, 7)
        self.started(app, 8, "i-1")
        self.assertEqual(len(ec2.launched), 1)

    def test_a_machine_that_ran_its_own_job_is_not_free_for_another(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 8)
        self.entry(app, 7), self.entry(app, 8)
        self.started(app, 8, "i-1")
        self.assertEqual(self.sweep(app)[0], ["7"])

    # ---- the sweep
    def test_the_sweep_sends_the_first_jobs_there_is_room_for_and_counts_those_under_way(self):
        app, ec2 = self.app(max_hosts=4)
        self.host(ec2, "i-1", 1)
        app.note_start(DOLPHIN, 1, "i-1")
        self.entry(app, 2, sent=self.T0 - 10)              # handed on 10 s ago: a place, and no second try
        self.entry(app, 3, age=50), self.entry(app, 4, age=900), self.entry(app, 5, age=10, size="lq")
        jobs, events = self.sweep(app)
        self.assertEqual(jobs, ["5", "4"])
        self.assertEqual(events[0]["busy"], ["i-1"])
        self.assertEqual(self.sweep(app)[0], [], "both are under way")
        self.assertEqual(self.metric(app, "WaitingWithRoomSeconds"), [0, 0], "the pool is full")

    def test_a_retry_event_launches_through_the_same_checks(self):
        app, ec2 = self.app()
        self.entry(app, 7)
        _, (event,) = self.sweep(app)
        self.assertEqual(app.handler(event, None)["outcome"], "launched")
        self.assertEqual(app.handler(event, None)["outcome"], "exists")
        self.assertEqual(len(ec2.launched), 1)

    def test_an_entry_for_a_job_long_gone_launches_nothing_and_leaves(self):
        for status in (404, None):
            app, ec2 = self.app()
            self.entry(app, 7)
            app.github.job_status[7] = status or "completed"
            _, (event,) = self.sweep(app)
            app.handler(event, None)
            self.assertEqual((ec2.launched, self.jobs(app)), ([], {}))

    def test_a_job_that_no_machine_ever_serves_is_tried_less_and_less(self):
        app, ec2 = self.app()
        self.entry(app, 7, age=0)
        at, tries = [0], []
        app.now = lambda: NOW + timedelta(seconds=at[0])
        app.confirm_open = lambda *a: None
        for at[0] in range(0, 86400 + 7200, 60):
            _, events = self.sweep(app)
            if events:   # its machine comes up, finds nothing and ends
                tries.append(at[0])
                app.save_entry({**events[0]["job"], "sent": self.T0 + at[0], "tries": events[0]["job"]["tries"] + 1})
        self.assertEqual(tries[:7], [0, 60, 120, 240, 480, 1080, 2880])
        self.assertLess(len(tries), 55)
        self.assertLess(max(tries), 86400)
        self.assertEqual(self.jobs(app), {}, "GitHub fails a job queued for a day")

    def test_a_job_whose_launches_keep_failing_takes_no_room_from_the_others(self):
        app, ec2 = self.app(max_hosts=1)
        self.entry(app, 7, age=900, failures=5, failed=self.T0 - 5, again=self.T0 + 45), self.entry(app, 8)
        self.assertEqual(self.sweep(app)[0], ["8"])

    def test_a_retry_under_way_takes_its_place_whatever_failed_before(self):
        app, ec2 = self.app(max_hosts=1)
        self.entry(app, 7, age=900, failures=5, failed=self.T0 - 60), self.entry(app, 8)
        self.assertEqual(self.sweep(app)[0], ["7"], "one place, and the next pass gives it to no other")

    def test_the_alarm_sees_a_job_whose_every_launch_fails(self):
        """A failure comes seconds after the sweep that sent the job, and the retry with the next minute's."""
        app, ec2 = self.app()
        self.entry(app, 7)
        at, tried = [0], []
        app.now = lambda: NOW + timedelta(seconds=at[0])
        app.deliver = lambda *a, **kw: tried.append(at[0]) or {"outcome": "failed"}
        app.SWEEP_PASSES = 1
        for minute in range(8):
            at[0] = minute * 60
            _, events = self.sweep(app)
            at[0] += 5
            for event in events:
                app.handler(event, None)
        self.assertEqual(tried, [n * 60 + 5 for n in range(8)])
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched"), [0, 0] + [1] * 6)

    def test_a_job_that_failed_before_the_pool_filled_is_not_counted_as_failing_for_ever(self):
        app, ec2 = self.app(max_hosts=1)
        self.host(ec2, "i-1", 1)
        app.note_start(DOLPHIN, 1, "i-1")
        self.entry(app, 7, failures=4, failed=self.T0 - 60)
        self.sweep(app)
        app.now = lambda: NOW + timedelta(minutes=4)
        self.sweep(app)
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched"), [1, 0])

    def test_the_alarm_sees_failing_launches_also_when_more_jobs_wait_than_there_are_places(self):
        app, ec2 = self.app(max_hosts=1)
        for n in range(1, 4):
            self.entry(app, n, failures=3, failed=self.T0 - 55)
        self.sweep(app)
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched"), [3])

    def test_a_full_pool_is_noted_for_a_job_that_waits_for_its_next_try_too(self):
        app, ec2 = self.app()
        repos = app.config()[0]
        repos[DOLPHIN]["max_vcpus"] = 32
        app.config = lambda: (repos, [])
        self.host(ec2, "i-1", 1)
        app.note_start(DOLPHIN, 1, "i-1")
        self.entry(app, 7, age=900, tries=5, sent=self.T0 - 300)
        self.assertEqual(self.sweep(app)[0], [])
        self.assertEqual(self.metric(app, "WaitingWithRoomSeconds"), [0])

    def test_room_reserved_for_a_job_that_was_cancelled_is_given_back_within_a_minute(self):
        app, ec2 = self.app()
        repos = app.config()[0]
        repos[DOLPHIN].update(budget_group="g", max=64, throttled_max=8, max_vcpus=None)
        app.config = lambda: (repos, [])
        app.budget_groups = lambda: {"g": {"burst_max": 64, "burst_max_vcpus": 1024, "throttled_vcpus": 68}}
        app.read_bucket = lambda group: {"throttled": True}
        self.host(ec2, "i-1", 1), self.host(ec2, "i-2", 2, size="s")
        for job, host in ((1, "i-1"), (2, "i-2")):
            app.note_start(DOLPHIN, job, host)
        self.entry(app, 7, age=900, seen=self.T0 - 60), self.entry(app, 8, age=20, size="s")
        for n in range(20, 40):
            self.entry(app, n, age=600, seen=self.T0 - 600, size="s", sent=self.T0 - 5)
        app.fake_dynamo.waiting["waiting/g"] = {
            "group": {"S": "waiting/g"}, "repo": {"S": DOLPHIN}, "job": {"S": "7"}, "created": {"N": str(self.T0 - 900)},
            "vcpus": {"N": "32"}, "expires": {"N": str(self.T0 + 400)}}
        app.github.job_status[7] = "completed"
        self.sweep(app)
        self.assertNotIn("7", self.jobs(app))

    def test_a_job_s_wait_starts_when_the_front_got_its_event(self):
        """Neither when a delivery held in Lambda's queue ran, nor when GitHub made a job that then waited for an approval."""
        app, ec2 = self.app(max_hosts=0)
        app.github.created[7] = (NOW - timedelta(days=3)).isoformat()
        app.handler({"repo": DOLPHIN, "action": "queued", "delivery": {"id": "d", "received_at": self.T0 - 90.5}, "workflow_job": {
            "id": 7, "run_id": 5, "labels": ["self-hosted", "dolphin", "l"]}}, None)
        self.assertEqual(self.jobs(app)["7"]["created"], {"S": str(self.T0 - 91)})

    def test_a_job_held_for_days_before_it_was_queued_is_listed_when_its_event_is_lost(self):
        app, ec2 = self.app()
        self.run_listed(app, 50, [{"id": 9, "status": "queued", "labels": ["self-hosted", "dolphin", "l"],
                                   "created_at": (NOW - timedelta(days=3)).isoformat()}])
        app.handler({"reconcile": True}, None)
        self.assertEqual(self.sweep(app)[0], ["9"])

    def test_a_full_pool_that_frees_a_place_now_and_then_still_counts_as_full(self):
        """Each pass finds one place and gives it away: the jobs left over wait because the pool is full."""
        app, ec2 = self.app(max_hosts=2)
        self.host(ec2, "i-1", 1)
        app.note_start(DOLPHIN, 1, "i-1")
        for n in range(7, 10):
            self.entry(app, n, age=900)
        self.assertEqual(len(self.sweep(app)[0]), 1)
        self.assertEqual(self.metric(app, "WaitingWithRoomSeconds"), [0])

    def test_deliveries_that_run_out_of_time_or_have_no_token_do_not_look_like_launches(self):
        for answer in (app_error := "out of time", {"skipped": "no controller token"}, {"outcome": "deferred"}):
            app, ec2 = self.app(max_hosts=2)
            for n in range(1, 5):
                self.entry(app, n, age=600)
            at, app.SWEEP_PASSES = [0], 1
            app.now = lambda: NOW + timedelta(seconds=at[0])

            def deliver(*a, **kw):
                if answer == app_error:
                    raise app.OutOfTime("the decision lock")
                return dict(answer)
            app.deliver, app.confirm_open = deliver, lambda *a: None
            for at[0] in range(0, 300, 60):
                for event in self.sweep(app)[1]:
                    app.handler(event, None)
            self.assertGreaterEqual(self.metric(app, "WaitingWithRoomSeconds")[-1], 240, answer)   # noted once, in the first pass
            self.assertGreater(self.metric(app, "PollerQueuedUnlaunched")[-1], 0, answer)

    def test_the_same_queued_event_later_does_not_make_the_job_young_again(self):
        app, ec2 = self.app(max_hosts=0)
        self.entry(app, 7, age=7200, tries=3)
        self.queued(app, 7)
        self.assertEqual({k: self.jobs(app)["7"][k]["S"] for k in ("created", "tries")}, {"created": str(self.T0 - 7200), "tries": "3"})

    def test_a_job_that_left_the_list_for_its_age_is_not_listed_again(self):
        """Should GitHub go on calling it queued: machines would start for it for ever."""
        app, ec2 = self.app()
        self.entry(app, 9, age=86401)
        self.run_listed(app, 50, [{"id": 9, "status": "queued", "labels": ["self-hosted", "dolphin", "l"],
                                   "created_at": (NOW - timedelta(days=1, seconds=1)).isoformat()}])
        for days in (0, 0, 1, 2):
            app.now = lambda: NOW + timedelta(days=days)
            app.handler({"reconcile": True}, None)
            self.assertEqual(self.sweep(app)[0], [])
        self.assertEqual(self.jobs(app), {})

    def test_a_job_queued_long_after_it_was_made_is_aged_from_the_last_read_without_it(self):
        app, ec2 = self.app()
        repos, runs = app.config()[0], {"5": ["x", self.T0 - 120, 0, []]}
        jobs = [{"id": 7, "status": "queued", "labels": ["self-hosted", "dolphin", "l"], "created_at": (NOW - timedelta(hours=2)).isoformat()}]
        app.note_run(DOLPHIN, repos[DOLPHIN], app.read_open(repos), runs, {"id": 5, "created_at": NOW.isoformat()}, "queued", jobs, True)
        self.assertEqual({k: self.jobs(app)["7"][k]["S"] for k in ("created", "born")},
                         {"created": str(self.T0 - 120), "born": str(self.T0 - 7200)})

    def test_a_job_whose_run_was_held_as_a_whole_is_aged_from_its_release(self):
        """The merge queue's runs wait in a concurrency group, in neither of the lists that the reconcile reads."""
        app, ec2 = self.app()
        repos, run = app.config()[0], {"id": 5, "created_at": (NOW - timedelta(hours=2)).isoformat(), "updated_at": (NOW - timedelta(seconds=9)).isoformat()}
        jobs = [{"id": 7, "status": "queued", "labels": ["self-hosted", "dolphin", "l"], "created_at": (NOW - timedelta(hours=2)).isoformat()}]
        app.note_run(DOLPHIN, repos[DOLPHIN], app.read_open(repos), {}, run, "queued", jobs, True)
        self.assertEqual(self.jobs(app)["7"]["created"], {"S": str(self.T0 - 9)})

    def test_github_s_time_is_stored_also_when_a_delivery_runs_out_of_time_or_only_a_confirmation_reads_it(self):
        app, ec2 = self.app(max_hosts=0)
        app.github.created[7] = app.github.created[8] = (NOW - timedelta(days=3)).isoformat()
        app.ensure_runner = mock.Mock(side_effect=app.OutOfTime("the decision lock"))
        self.queued(app, 7)
        self.entry(app, 8, age=600, seen=self.T0 - 600)
        self.sweep(app)
        self.assertEqual({j: self.jobs(app)[j]["born"]["S"] for j in ("7", "8")}, dict.fromkeys(("7", "8"), str(self.T0 - 3 * 86400)))

    def test_an_answer_stores_when_github_made_the_job_for_the_order_of_reservations(self):
        app, ec2 = self.app(max_hosts=0)
        app.github.created[7] = (NOW - timedelta(days=3)).isoformat()
        self.queued(app, 7)
        self.assertEqual({k: self.jobs(app)["7"][k]["S"] for k in ("created", "born")},
                         {"created": str(self.T0), "born": str(self.T0 - 3 * 86400)})

    def test_an_outage_with_more_jobs_than_places_does_not_look_like_a_full_pool(self):
        """Every launch fails, so the pool is empty: the alarms must see the wait through all of it."""
        app, ec2 = self.app(max_hosts=3)
        for n in range(1, 8):
            self.entry(app, n, age=600, size="lq")
        at = [0]
        app.now = lambda: NOW + timedelta(seconds=at[0])
        app.deliver = lambda *a, **kw: {"outcome": "failed"}
        app.SWEEP_PASSES, app.confirm_open = 1, lambda *a: None
        for at[0] in range(0, 240, 10):   # a delivery answers after the next pass has looked
            _, events = self.sweep(app)
            self.assertLessEqual(len(events), 3)
            if at[0]:
                for event in under_way:
                    app.handler(event, None)
            under_way = events
        self.assertEqual([k for _, k in app.fake_dynamo.items if k.startswith("full#") and at[0] > 90
                          and int(app.fake_dynamo.items["__open__", k]["at"]["S"]) > self.T0 + 60], [])
        self.assertGreater(self.metric(app, "WaitingWithRoomSeconds")[-1], 150)

    def test_jobs_that_wait_for_their_next_try_do_not_fill_the_pool_on_paper(self):
        app, ec2 = self.app(max_hosts=2)
        for n in range(1, 4):
            self.entry(app, n, age=900, tries=5, sent=self.T0 - 300)
        self.assertEqual(self.sweep(app)[0], [])
        self.assertEqual(self.metric(app, "WaitingWithRoomSeconds"), [900])
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched"), [3])

    def test_two_readers_of_one_start_deal_with_the_machine_once(self):
        """The same event twice at the same moment: neither sees the other's mark in what it read."""
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        self.entry(app, 7)
        app.note_start(DOLPHIN, 8, "i-1")
        books = [app.read_open(app.config()[0]) for _ in range(2)]
        self.assertEqual([app.note_taken(book, ec2.instances) for book in books], [["i-1"], []])

    def test_a_job_is_not_sent_while_its_lost_machine_still_settles(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7, age_min=0.5)
        self.entry(app, 7)
        self.started(app, 8, "i-1")
        self.assertEqual((ec2.launched, self.sweep(app)[0]), ([], []), "decide() would answer 'host taken'")
        app.now = lambda: NOW + timedelta(seconds=31)
        self.assertEqual(self.sweep(app)[0], ["7"])

    def test_an_update_brings_back_no_job_that_has_left_the_list(self):
        app, _ = self.app()
        started, gone = self.entry(app, 7), self.entry(app, 8)
        app.note_start(DOLPHIN, 7, "i-1")
        app.delete_open(f"{DOLPHIN}#8")
        self.assertEqual([app.save_entry(started), app.save_entry(gone), self.jobs(app)], [False, False, {}])

    def test_a_machine_long_up_does_not_count_as_free(self):
        for age_min, sent in ((2, []), (4, ["7"])):
            app, ec2 = self.app()
            self.host(ec2, "i-1", 9, age_min=age_min)   # no event said that it started a job
            self.entry(app, 7)
            self.assertEqual(self.sweep(app)[0], sent)

    def test_an_outage_does_not_count_against_the_jobs_that_waited_through_it(self):
        app, ec2 = self.app(max_hosts=9)
        for n in range(1, 6):
            self.entry(app, n, age=60)
            app.github.job_status[n] = 500
        at = [0]
        app.now = lambda: NOW + timedelta(seconds=at[0])
        app.SWEEP_PASSES = 1
        for at[0] in range(0, 1200, 60):
            if at[0] == 900:
                app.github.job_status.clear()
            for event in self.sweep(app)[1]:
                with contextlib.suppress(Exception):
                    app.handler(event, None)
            if at[0] == 600:
                self.assertEqual(self.metric(app, "PollerQueuedUnlaunched")[-1], 5, "the alarm still sees them")
            if at[0] == 840:
                self.assertEqual({j["tries"]["S"] for j in self.jobs(app).values()}, {"0"}, "nor against the tries after it")
            if at[0] == 960:
                self.assertEqual(len(ec2.launched), 5)

    def test_what_was_read_before_a_job_started_does_not_list_it_again(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        repos, run = app.config()[0], {"id": 5, "created_at": NOW.isoformat()}
        jobs = [{"id": 7, "status": "queued", "labels": ["self-hosted", "dolphin", "l"], "created_at": (NOW - timedelta(minutes=6)).isoformat()}]
        book = app.read_open(repos)
        self.started(app, 7, "i-1")
        app.note_run(DOLPHIN, repos[DOLPHIN], book, {}, run, "queued", jobs, True)
        self.assertEqual((self.jobs(app), book["jobs"]), ({}, {}))
        app.delete_open(f"{DOLPHIN}#7", app.WAITS)
        self.assertIn(("__open__", f"{DOLPHIN}#7"), app.fake_dynamo.items)
        app.now = lambda: NOW + timedelta(minutes=16)
        self.sweep(app)
        self.assertNotIn(("__open__", f"{DOLPHIN}#7"), app.fake_dynamo.items, "the mark goes in the end")

    def test_a_job_github_does_not_show_yet_can_be_listed_again(self):
        """The event may come before GitHub's API knows the job: only GitHub's word that it started keeps it off."""
        app, ec2 = self.app()
        app.github.job_status[7] = 404
        self.queued(app, 7)
        self.assertEqual(self.jobs(app), {})
        del app.github.job_status[7]
        self.assertTrue(app.save_entry(app.new_entry(DOLPHIN, 7, "l"), new=True))

    def test_the_sweep_asks_github_about_a_job_it_has_not_heard_of_for_a_while(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7), self.host(ec2, "i-2", 8)
        old = self.T0 - 400
        self.entry(app, 7, age=400, seen=old), self.entry(app, 8, age=400, seen=old), self.entry(app, 9, age=20)
        app.github.job_status[8], app.github.job_details[8] = "in_progress", {"runner_name": "i-1"}   # no event said so
        self.assertEqual(self.sweep(app)[0], ["7"], "one machine more: 7 or 9 may have 8's")
        self.assertEqual(sorted(self.jobs(app)), ["7", "9"])
        self.assertEqual(self.jobs(app)["7"]["seen"], {"S": str(self.T0)})
        self.assertIn(("__open__", "ran#i-1"), app.fake_dynamo.items)
        self.assertEqual(sum("/actions/jobs/" in c[1] for c in app.github.calls), 2)

    def test_the_alarm_s_number_counts_from_when_the_pool_was_last_full(self):
        app, ec2 = self.app(max_hosts=1)
        self.entry(app, 7, age=900, sent=self.T0 - 5)
        self.sweep(app)
        app.put_open("full#repo:" + DOLPHIN, 60, at=self.T0 - 200)
        self.sweep(app)
        self.assertEqual(self.metric(app, "WaitingWithRoomSeconds"), [900, 200])
        self.assertEqual(self.metric(app, "PollerTicks"), [1, 1])

    def test_a_throttled_budget_s_caps_bound_what_the_sweep_sends(self):
        app, ec2 = self.app()
        repos = app.config()[0]
        repos[DOLPHIN].update(budget_group="g", max=64, throttled_max=8, max_vcpus=None)
        app.budget_groups = lambda: {"g": {"burst_max": 64, "burst_max_vcpus": 1024, "throttled_vcpus": 68}}
        entries = [self.entry(app, n, age=n) for n in range(1, 9)]
        for throttled, sent in ((True, ["1", "2", "8"]), (False, [str(n) for n in range(1, 9)])):   # 8: to reserve its room
            app.read_bucket = lambda group: {"throttled": throttled}
            self.assertEqual([e["id"] for e in app.with_room(repos, app.read_open(repos), [], entries)], sent)

    def test_room_reserved_for_an_older_large_job_is_not_given_to_younger_small_ones(self):
        """Nothing but decide() renews the reservation, so the job must be sent although it does not fit."""
        app, ec2 = self.app()
        repos = app.config()[0]
        repos[DOLPHIN].update(budget_group="g", max=64, throttled_max=8, max_vcpus=None)
        app.budget_groups = lambda: {"g": {"burst_max": 64, "burst_max_vcpus": 1024, "throttled_vcpus": 68}}
        app.read_bucket = lambda group: {"throttled": True}
        self.host(ec2, "i-1", 1), self.host(ec2, "i-2", 2, size="s")   # 40 of the 68 vCPUs
        large, small = self.entry(app, 7, age=900), self.entry(app, 8, age=20, size="s")
        sent = lambda: [e["id"] for e in app.with_room(repos, app.read_open(repos), ec2.instances, [small, large])]

        def reserve(seconds, job="7"):
            app.fake_dynamo.waiting["waiting/g"] = {
                "group": {"S": "waiting/g"}, "repo": {"S": DOLPHIN}, "job": {"S": job}, "created": {"N": str(large["created"])},
                "vcpus": {"N": "32"}, "expires": {"N": str(self.T0 + seconds)}}
        self.assertEqual(sent(), ["8", "7"], "it makes its reservation")
        reserve(470)
        self.assertEqual(sent(), [], "which then holds")
        reserve(200)
        self.assertEqual(sent(), ["7"], "and is renewed in time")
        older = self.entry(app, 6, age=1200)
        small["born"] = large["born"] = self.T0 - 9000   # 7 was held for an approval; 8 was made in the same second
        reserve(200)
        app.fake_dynamo.waiting["waiting/g"]["created"] = {"N": str(self.T0 - 9000)}
        self.assertEqual([e["id"] for e in app.with_room(repos, app.read_open(repos), ec2.instances, [older, small, large])], ["7"],
                         "decide()'s order: 6 does not take over, and 8 is not sent in vain")
        app.delete_open(f"{DOLPHIN}#6")
        second = self.entry(app, 9, age=20, size="s")
        small["born"] = second["born"] = self.T0 - 9001   # queued after 7, made before it: both come first, and fit
        self.assertEqual([e["id"] for e in app.with_room(repos, app.read_open(repos), ec2.instances, [small, second])], ["8", "9"],
                         "a reservation holds back no job older than its own")
        app.delete_open(f"{DOLPHIN}#9")
        small["born"], large["born"] = self.T0 - 20, self.T0 - 900
        reserve(470, job="99")
        self.assertEqual(sent(), ["8", "7"], "one whose job has left the list holds nothing")

    def test_a_job_of_a_size_no_longer_configured_does_not_stop_the_sweep(self):
        app, ec2 = self.app()
        self.entry(app, 7, size="fcvm-arm64", age=900), self.entry(app, 8)
        self.assertEqual(self.sweep(app)[0], ["8"])
        self.assertEqual(self.metric(app, "PollerTicks"), [1])
        self.assertIn("7", self.jobs(app), "kept, should the size come back")

    def test_a_job_that_cannot_be_handed_on_does_not_stop_the_others(self):
        app, ec2 = self.app()
        self.entry(app, 7, age=200), self.entry(app, 8)
        invoke = app.fake_lambda.invoke

        def refuse(**kw):
            if json.loads(kw["Payload"])["job"]["id"] == "7":
                raise Refused("TooManyRequestsException")
            invoke(**kw)
        app.lambda_client = types.SimpleNamespace(invoke=refuse)
        with self.assertRaises(RuntimeError):
            app.handler({"sweep": True}, None)
        self.assertEqual({json.loads(c["Payload"])["job"]["id"] for c in app.fake_lambda.calls}, {"8"})
        self.assertEqual(self.metric(app, "PollerTicks"), [1])

    def test_jobs_github_does_not_answer_for_let_the_others_be_asked_about(self):
        app, ec2 = self.app(max_hosts=0)
        for n in range(20, 32):
            self.entry(app, n, age=900, seen=self.T0 - 900)
            app.github.job_status[n] = 500
        self.entry(app, 7, age=400, seen=self.T0 - 400)
        app.github.job_status[7] = "completed"
        for n in range(2):
            app.now = lambda: NOW + timedelta(minutes=n)
            self.sweep(app)
        self.assertNotIn("7", self.jobs(app))
        self.assertEqual(len(self.jobs(app)), 12)

    def test_a_repo_without_a_token_takes_no_other_s_calls(self):
        app, ec2 = self.app(max_hosts=0)
        for n in range(20, 32):
            self.entry(app, n, repo=IMAGINE, age=900, seen=self.T0 - 900)
        self.entry(app, 7, age=400, seen=self.T0 - 400)
        app.github.job_status[7] = "completed"
        app.repo_pat = lambda cfg, permissions=None, real=app.repo_pat: None if cfg["label"] == "imagine" else real(cfg)
        self.sweep(app)
        self.assertNotIn("7", self.jobs(app))

    def test_a_slow_github_holds_a_sweep_up_for_one_round_of_calls(self):
        app, ec2 = self.app()
        for n in range(20, 40):
            self.entry(app, n, age=900, seen=self.T0 - 900)
        rounds = []
        app.side_by_side = lambda work, items: rounds.append(len(items)) or [work(i) for i in items]
        self.sweep(app)
        self.assertEqual(rounds, [app.READERS])

    def test_a_start_that_a_delivery_noted_first_still_frees_the_job_whose_machine_it_was(self):
        """GitHub may start a job before its own `queued` delivery has asked about it."""
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        self.entry(app, 7, tries=5, sent=self.T0 - 118)
        app.github.job_status[8], app.github.job_details[8] = "in_progress", {"runner_name": "i-1"}
        self.queued(app, 8)
        self.assertEqual(ec2.launched, [])
        self.started(app, 8, "i-1")
        self.assertEqual(len(ec2.launched), 1)
        self.started(app, 8, "i-1")
        self.assertEqual(len(ec2.launched), 1, "once")

    def test_the_sweep_frees_the_job_whose_machine_was_taken_when_no_event_said_so(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        self.entry(app, 7, tries=5, sent=self.T0 - 118)
        app.note_start(DOLPHIN, 8, "i-1")
        self.assertEqual(self.sweep(app)[0], ["7"])
        self.assertEqual(self.jobs(app)["7"]["tries"], {"S": "0"})

    def test_a_try_already_under_way_is_not_forgotten_when_the_machine_before_it_is_noted(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7, age_min=5)
        self.entry(app, 7, tries=2, sent=self.T0 - 20)
        app.note_start(DOLPHIN, 8, "i-1")
        self.assertEqual(self.sweep(app)[0], [])
        self.assertEqual({k: self.jobs(app)["7"][k]["S"] for k in ("sent", "tries")}, {"sent": str(self.T0 - 20), "tries": "1"})

    def test_a_job_refused_although_the_sweep_saw_room_is_not_sent_again_at_once(self):
        app, ec2 = self.app()
        self.entry(app, 7)
        at = [0]
        app.now = lambda: NOW + timedelta(seconds=at[0])
        app.deliver = lambda *a, **kw: {"outcome": "cap"}
        sent = []
        app.SWEEP_PASSES = 1
        for at[0] in range(0, 60, 10):
            _, events = self.sweep(app)
            for event in events:
                sent.append(at[0])
                app.handler(event, None)
        self.assertEqual(sent, [0, 30])
        self.assertLessEqual(max(self.metric(app, "WaitingWithRoomSeconds")[1:]), 30, "decide() found no room")

    def test_one_repo_at_its_cap_does_not_silence_another_s_alarm(self):
        app, ec2 = self.app()
        repos = app.config()[0]
        for repo in (DOLPHIN, IMAGINE):
            repos[repo].update(budget_group="g", label="dolphin", max=64, max_vcpus=None)
        repos[DOLPHIN]["max"] = 1
        app.config = lambda: (repos, [])
        app.budget_groups = lambda: {"g": {"burst_max": 64, "burst_max_vcpus": 1024, "throttled_vcpus": 68}}
        app.read_bucket = lambda group: {"throttled": False}
        self.host(ec2, "i-1", 1)
        app.note_start(DOLPHIN, 1, "i-1")
        self.entry(app, 7, age=900), self.entry(app, 8, repo=IMAGINE, age=600, tries=4, sent=self.T0 - 100)
        self.assertEqual(self.sweep(app)[0], [], "7 has no room, 8 waits for its next try")
        self.assertEqual(self.metric(app, "WaitingWithRoomSeconds"), [600])

    def test_a_job_that_only_waits_for_room_is_not_one_that_cannot_be_launched(self):
        app, ec2 = self.app(max_hosts=1)
        self.host(ec2, "i-1", 1)
        app.note_start(DOLPHIN, 1, "i-1")
        self.entry(app, 7, age=900, tries=2, sent=self.T0 - 300)
        self.sweep(app)
        ec2.instances.clear()
        app.fake_dynamo.items.pop(("__open__", "full#repo:" + DOLPHIN))
        self.sweep(app)
        self.assertEqual(self.metric(app, "PollerQueuedUnlaunched"), [0, 1])

    def test_ended_machines_leave_the_list(self):
        app, ec2 = self.app()
        for host, age in (("i-old", 700), ("i-new", 60)):
            app.put_open("ran#" + host, 60, by=1, at=self.T0 - age)
        self.sweep(app)
        self.assertEqual([k[1] for k in app.fake_dynamo.items if k[0] == "__open__"], ["ran#i-new"])

    # ---- the reconcile
    def run_listed(self, app, run, jobs, status="queued"):
        app.github.runs.setdefault((DOLPHIN, status), []).append(run)
        app.github.jobs[run] = jobs

    def test_the_reconcile_finds_a_job_and_a_start_nobody_told_us_of(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7)
        self.entry(app, 7), self.entry(app, 8)
        self.run_listed(app, 50, [{"id": 9, "status": "queued", "labels": ["self-hosted", "dolphin", "l"],
                                   "created_at": (NOW - timedelta(seconds=300)).isoformat()}])
        self.run_listed(app, 51, [{"id": 8, "status": "in_progress", "runner_name": "i-1", "labels": ["self-hosted", "dolphin", "l"]}],
                        "in_progress")
        app.handler({"reconcile": True}, None)
        self.assertEqual(sorted(self.jobs(app)), ["7", "9"])
        self.assertEqual(ec2.launched, [], "the sweep launches")
        self.assertEqual(self.sweep(app)[0], ["9", "7"])
        self.assertEqual(self.metric(app, "OldestQueuedSeconds"), [300])

    def test_the_machines_that_found_no_job_are_counted(self):
        app, ec2 = self.app()
        self.host(ec2, "i-1", 7, age_min=15), self.host(ec2, "i-2", 8, age_min=2)
        app.handler({"reconcile": True}, None)
        ec2.instances.pop(0)
        app.handler({"reconcile": True}, None)
        self.assertEqual(self.metric(app, "HostsWithoutJob", DOLPHIN), [1, 0])

    def test_a_round_reads_the_runs_unread_the_longest_first(self):
        app, ec2 = self.app()
        app.FIND_CALLS = 2 + 4
        for run in range(100, 110):
            self.run_listed(app, run, [])
        rounds = []
        for n in range(3):
            app.now = lambda: NOW + timedelta(minutes=2 * n)
            app.github.calls.clear()
            app.handler({"reconcile": True}, None)
            rounds.append({int(m[1]) for c in app.github.calls if (m := re.search(r"labs/actions/runs/(\d+)/jobs", c[1]))})
        self.assertEqual(rounds, [{100, 101, 102, 103}, {104, 105, 106, 107}, {108, 109, 100, 101}])   # read side by side

    def test_a_run_the_round_had_no_time_for_keeps_its_place_and_one_github_fails_gives_way(self):
        app, ec2 = self.app()
        repos, book = app.config()[0], {"jobs": {}, "ran": {}, "told": set(), "full": {}}
        run, runs = {"id": 5, "updated_at": "x", "created_at": NOW.isoformat()}, {"5": ["x", 1, 0, []]}
        app.note_run(DOLPHIN, repos[DOLPHIN], book, runs, run, "queued", [], None)
        self.assertEqual(runs["5"][1], 1)
        app.note_run(DOLPHIN, repos[DOLPHIN], book, runs, run, "queued", [], False)
        self.assertEqual(runs["5"][1], self.T0)
        for run in range(100, 104):
            self.run_listed(app, run, [])
        reads = lambda: [int(m[1]) for c in app.github.calls if (m := re.search(r"labs/actions/runs/(\d+)/jobs", c[1]))]
        real = app.github
        app.pages = lambda repo, path, *a, pages=app.pages: (
            (_ for _ in ()).throw(app.OutOfTime("GitHub")) if "/jobs" in path else pages(repo, path, *a))
        app.handler({"reconcile": True}, None)
        self.assertEqual(json.loads(app.fake_dynamo.state["runs/" + DOLPHIN]["runs"]["S"]), {})

    # ---- the switch
    def test_the_switch_brings_back_the_tick_without_a_deploy(self):
        app, ec2 = self.app()
        self.assertEqual(app.handler({"tick": True}, None), {"open jobs": "on"})
        self.entry(app, 7)
        before = json.dumps(sorted(app.fake_dynamo.items))
        app.fake_dynamo.switch = {"group": {"S": "switch/open-jobs"}, "state": {"S": "off"}}
        self.assertEqual(app.handler({"sweep": True}, None), {"open jobs": "off"})
        self.assertIn("launched", app.handler({"tick": True}, None))
        self.assertEqual(self.started(app, 7, "i-1"), {"ignored": "action"})
        self.assertEqual(json.dumps(sorted(app.fake_dynamo.items)), before, "the list is left as it was")
        app.fake_dynamo.switch = {"group": {"S": "switch/open-jobs"}, "state": {"S": "on"}}
        self.assertEqual(app.handler({"tick": True}, None), {"open jobs": "on"})

    def test_an_unreadable_switch_stays_as_it_was(self):
        app, _ = self.app()
        for state in ("off", "on"):
            app.fake_dynamo.switch = {"group": {"S": "switch/open-jobs"}, "state": {"S": state}}
            app.handler({"tick": True}, None)
            with mock.patch.object(type(app.fake_dynamo), "get_item", side_effect=TimeoutError):
                app.LISTENING[0] = None
                self.assertEqual(app.listening(), state == "on")


class BootstrapTests(unittest.TestCase):
    def test_the_credential_poll_waits_through_access_denied(self):
        # Before the controller writes the parameter there is no tag for the role's condition to
        # match, so SSM answers AccessDenied. That must mean "not yet", not "give up".
        text = BOOTSTRAP.read_text()
        poll = text.split("BOOTSTRAP_CREDENTIAL=$(python3 - \"$INSTANCE_ID\" \"$CONTROL_REGION\" <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        tmp = Path(tempfile.mkdtemp(prefix="poll."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        (tmp / "botocore").mkdir()
        (tmp / "botocore" / "__init__.py").write_text("")
        (tmp / "botocore" / "exceptions.py").write_text(
            "class ClientError(Exception):\n"
            "    def __init__(self, code):\n"
            "        super().__init__(code); self.response = {'Error': {'Code': code}}\n")
        (tmp / "boto3.py").write_text(
            "import botocore.exceptions as e\n"
            "class _NotFound(Exception): pass\n"
            "class _SSM:\n"
            "    class exceptions: ParameterNotFound = _NotFound\n"
            "    calls = 0\n"
            "    def get_parameter(self, Name, WithDecryption):\n"
            "        _SSM.calls += 1\n"
            "        if _SSM.calls == 1: raise e.ClientError('AccessDeniedException')\n"
            "        return {'Parameter': {'Value': 'TOKEN'}}\n"
            "    def delete_parameter(self, Name): pass\n"
            "def client(name, region_name=None):\n"
            "    assert region_name == 'us-west-1', region_name\n"
            "    return _SSM()\n")
        out = subprocess.run(["python3", "-c", poll, "i-0123", "us-west-1"], capture_output=True, text=True,
                             env={"PYTHONPATH": str(tmp), "PATH": "/usr/bin:/bin"}, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "TOKEN")

    def test_bootstrap_is_ephemeral_verified_and_keeps_the_token_off_argv(self):
        text = BOOTSTRAP.read_text()
        subprocess.run(["bash", "-n", str(BOOTSTRAP)], check=True)
        self.assertIn("trap 'sync; shutdown -h now' EXIT", text)
        self.assertIn('sha256sum -c -', text)
        self.assertRegex(text, r"RUNNER_SHA256='[0-9a-f]{64}'")
        self.assertIn("--ephemeral", text)
        self.assertIn("ACTIONS_RUNNER_INPUT_TOKEN=$(cat) exec ./config.sh", text)
        self.assertNotIn('--token "$t"', text, "the registration token must never be on config.sh argv")
        self.assertIn("ssm.delete_parameter(Name=name)", text)
        self.assertIn("@@REPO@@", text)
        self.assertIn("@@LABELS@@", text)

    def test_a_host_registers_to_its_own_repository_only(self):
        # Run bootstrap's real registration step, rendered for Imagine, against a fake sudo and config.sh: the runner is
        # registered at the repository level, to https://github.com/ejc3/imagine, and a repository-level runner is never
        # given another repository's job (ejc3/fcvm's included, though both have one owner).
        app, *_ = load_app()
        rendered = app.user_data(IMAGINE, "imagine,l")
        self.assertIn("REGISTRATION='repository'", rendered)
        start = rendered.index("printf '%s' \"$BOOTSTRAP_CREDENTIAL\" | sudo -u runner")
        step = rendered[start:rendered.index("unset BOOTSTRAP_CREDENTIAL", start)]
        tmp = Path(tempfile.mkdtemp(prefix="register."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        (tmp / "bin").mkdir()
        (tmp / "bin" / "sudo").write_text('#!/bin/bash\n[ "$1 $2 $3" = "-u runner -H" ] || exit 9\nshift 3\nexec "$@"\n')
        (tmp / "config.sh").write_text('#!/bin/bash\nprintf "%s\\n" "$@" > args\nprintf %s "$ACTIONS_RUNNER_INPUT_TOKEN" > token\n')
        for f in (tmp / "bin" / "sudo", tmp / "config.sh"):
            f.chmod(0o755)
        script = ("REPO=$(sed -n \"s/^REPO='\\(.*\\)'$/\\1/p\" user-data); LABELS=$(sed -n \"s/^LABELS='\\(.*\\)'$/\\1/p\" user-data)\n"
                  "INSTANCE_ID=i-0abc WORK=/home/runner/work BOOTSTRAP_CREDENTIAL=REGTOKEN\n" + step)
        (tmp / "user-data").write_text(rendered)
        out = subprocess.run(["bash", "-c", script], cwd=tmp, capture_output=True, text=True, timeout=30,
                             env={"PATH": f"{tmp / 'bin'}:/usr/bin:/bin"})
        self.assertEqual(out.returncode, 0, out.stderr)
        args = (tmp / "args").read_text().split("\n")
        self.assertEqual(args[args.index("--url") + 1], f"https://github.com/{IMAGINE}")
        self.assertEqual(args[args.index("--labels") + 1], "imagine,l")
        self.assertIn("--ephemeral", args)
        self.assertNotIn("REGTOKEN", args)
        self.assertEqual((tmp / "token").read_text(), "REGTOKEN")

    def test_the_tool_cache_is_where_setup_python_interpreters_expect_it(self):
        # setup-python's prebuilt Pythons are linked against /opt/hostedtoolcache. From the
        # runner's default _work/_tool, a subprocess with a clean environment failed to load
        # libpython (dolphin-labs run 36367645699). The directory must exist, belong to the
        # runner, and be named in .env after config.sh and before run.sh starts the job.
        text = BOOTSTRAP.read_text()
        self.assertIn("TOOL_CACHE=/opt/hostedtoolcache\n", text)
        self.assertIn('install -d -o runner -g runner "$TOOL_CACHE"', text)
        env = text.index("printf 'AGENT_TOOLSDIRECTORY=%s\\nRUNNER_TOOL_CACHE=%s\\n' \"$TOOL_CACHE\" \"$TOOL_CACHE\" >> \"$DIR/.env\"")
        self.assertLess(text.index("exec ./config.sh"), env, "config.sh writes .env; append after it")
        self.assertLess(env, text.index("sudo -u runner -H ./run.sh"))
        self.assertLess(text.index('install -d -o runner -g runner "$TOOL_CACHE"'), env)

    def test_jobs_run_in_the_hosted_runners_work_directory(self):
        # actions/cache records a path outside the workspace relative to the workspace. From
        # actions-runner/_work, a Playwright cache saved on a hosted runner (workspace
        # /home/runner/work/<repo>/<repo>) restored one level too deep and the browsers were
        # missing (dolphin-labs run 36368925976).
        text = BOOTSTRAP.read_text()
        self.assertIn("WORK=/home/runner/work\n", text)
        self.assertIn('install -d -o runner -g runner "$WORK"', text)
        self.assertIn('--work "$4"\' \\\n    _ "$REPO" "$INSTANCE_ID" "$LABELS" "$WORK"\n', text)
        self.assertNotIn("--work _work", text)
        self.assertLess(text.index('install -d -o runner -g runner "$WORK"'), text.index("exec ./config.sh"))


def front_source():
    block = re.search(r'data "archive_file" "runner_webhook_front" \{.*?content\s*=\s*<<-EOF\n(.*?)\n\s*EOF\n', FRONT_TF, re.S)
    return textwrap.dedent(block.group(1))


class FakeLambda:
    def __init__(self):
        self.calls = []

    def invoke(self, **kw):
        self.calls.append(kw)


def load_front():
    client = FakeLambda()
    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda name, region_name=None: client
    sys.modules["boto3"] = fake_boto3
    import os
    os.environ.update({"WEBHOOK_SECRET": "s", "DELIVERY_TARGET": "arn:delivery", "FCVM_REPO": "ejc3/fcvm",
                       "APP_REPOS": json.dumps([COLTON, DOLPHIN, IMAGINE]), "APP_DELIVERY_TARGET": "arn:app"})
    ns = {}
    exec(compile(front_source(), "front", "exec"), ns)
    return ns["handler"], client


def signed(payload):
    import hashlib
    import hmac
    body = json.dumps(payload)
    return {"body": body, "headers": {"X-Hub-Signature-256": "sha256=" + hmac.new(b"s", body.encode(), hashlib.sha256).hexdigest(),
                                      "X-GitHub-Delivery": "d1"}}


class FrontTests(unittest.TestCase):
    JOB = {"id": 9, "run_id": 5, "labels": ["self-hosted", "cc-games", "xl"], "runner_name": None}

    def test_fcvm_and_repo_less_deliveries_take_exactly_the_old_path(self):
        handler, client = load_front()
        handler(signed({"action": "queued", "workflow_job": self.JOB}), None)
        handler(signed({"action": "queued", "workflow_job": self.JOB, "repository": {"full_name": "ejc3/fcvm"}}), None)
        self.assertEqual([c["FunctionName"] for c in client.calls], ["arn:delivery", "arn:delivery"])
        a, b = (json.loads(c["Payload"]) for c in client.calls)
        a["delivery"].pop("received_at"), b["delivery"].pop("received_at")
        self.assertEqual(a, b, "naming ejc3/fcvm must not change what its webhook receives")

    def test_served_repos_go_to_the_app_runner_queued_only(self):
        handler, client = load_front()
        r = handler(signed({"action": "queued", "workflow_job": self.JOB, "repository": {"full_name": "codercolton/Colton-Games"}}), None)
        self.assertEqual(r["statusCode"], 202)
        (call,) = client.calls
        self.assertEqual(call["FunctionName"], "arn:app")
        event = json.loads(call["Payload"])
        self.assertEqual((event["repo"], event["action"]), (COLTON, "queued"))
        self.assertEqual(event["workflow_job"], {"id": 9, "run_id": 5, "labels": ["self-hosted", "cc-games", "xl"]})
        self.assertAlmostEqual(event["delivery"]["received_at"], time.time(), delta=60)
        done = handler(signed({"action": "completed", "workflow_job": self.JOB, "repository": {"full_name": COLTON}}), None)
        self.assertEqual(done["statusCode"], 200)
        self.assertEqual(len(client.calls), 1)

    def test_imagine_goes_to_the_app_runner_and_fcvm_still_to_its_metal_webhook(self):
        # One owner, two paths: the front decides by the full repository name, never by the owner or the labels.
        handler, client = load_front()
        job = dict(self.JOB, labels=["self-hosted", "imagine", "l"])
        handler(signed({"action": "queued", "workflow_job": job, "repository": {"full_name": "ejc3/Imagine"}}), None)
        handler(signed({"action": "queued", "workflow_job": job, "repository": {"full_name": FCVM}}), None)
        handler(signed({"action": "completed", "workflow_job": job, "repository": {"full_name": IMAGINE}}), None)
        self.assertEqual([c["FunctionName"] for c in client.calls], ["arn:app", "arn:delivery"])
        self.assertEqual(json.loads(client.calls[0]["Payload"])["repo"], IMAGINE)
        self.assertNotIn("repo", json.loads(client.calls[1]["Payload"]), "fcvm's webhook is given no repository to act on")

    def test_a_failed_or_cancelled_job_on_one_of_our_hosts_reaches_the_app_runner(self):
        handler, client = load_front()
        job = dict(self.JOB, run_attempt=1, name="gym", conclusion="failure", runner_name="i-0123456789abcdef0",
                   completed_at="2026-10-18T17:05:47Z", steps=[{"name": "x"}], head_sha="abc")
        r = handler(signed({"action": "completed", "workflow_job": job, "repository": {"full_name": IMAGINE}}), None)
        self.assertEqual(r["statusCode"], 202)
        (call,) = client.calls
        self.assertEqual(call["FunctionName"], "arn:app")
        event = json.loads(call["Payload"])
        self.assertEqual((event["repo"], event["action"]), (IMAGINE, "completed"))
        self.assertEqual(event["workflow_job"], {"id": 9, "run_id": 5, "run_attempt": 1, "name": "gym", "conclusion": "failure",
                                                 "runner_name": "i-0123456789abcdef0", "completed_at": "2026-10-18T17:05:47Z"})
        handler(signed({"action": "completed", "workflow_job": dict(job, conclusion="cancelled"),
                        "repository": {"full_name": IMAGINE}}), None)
        self.assertEqual(len(client.calls), 2)

    def test_a_job_s_start_on_one_of_our_hosts_reaches_the_app_runner_and_no_other_start_does(self):
        handler, client = load_front()
        job = dict(self.JOB, runner_name="i-0123456789abcdef0", status="in_progress", steps=[])
        r = handler(signed({"action": "in_progress", "workflow_job": job, "repository": {"full_name": IMAGINE}}), None)
        self.assertEqual(r["statusCode"], 202)
        (call,) = client.calls
        event = json.loads(call["Payload"])
        self.assertEqual((call["FunctionName"], event["repo"], event["action"]), ("arn:app", IMAGINE, "in_progress"))
        self.assertEqual(event["workflow_job"], {"id": 9, "run_id": 5, "runner_name": "i-0123456789abcdef0"})
        for runner, repository in (("GitHub Actions 12", {"full_name": IMAGINE}), (None, {"full_name": IMAGINE}),
                                   ("i-0123456789abcdef0", {"full_name": FCVM}), ("i-0123456789abcdef0", None)):
            r = handler(signed({"action": "in_progress", "workflow_job": dict(job, runner_name=runner),
                                **({"repository": repository} if repository else {})}), None)
            self.assertEqual(r["statusCode"], 200, (runner, repository))
        self.assertEqual(len(client.calls), 1)

    def test_other_completions_never_reach_the_app_runner(self):
        # A success needs nothing (the host powers off), and a job no host of ours ran is not ours to rerun.
        handler, client = load_front()
        for conclusion, runner in (("success", "i-0123456789abcdef0"), ("skipped", "i-0123456789abcdef0"),
                                   ("failure", "GitHub Actions 12"), ("failure", None), ("timed_out", "i-0123456789abcdef0")):
            job = dict(self.JOB, conclusion=conclusion, runner_name=runner)
            r = handler(signed({"action": "completed", "workflow_job": job, "repository": {"full_name": IMAGINE}}), None)
            self.assertEqual(r["statusCode"], 200, (conclusion, runner))
        self.assertEqual(client.calls, [])

    def test_other_repositories_are_dropped(self):
        handler, client = load_front()
        r = handler(signed({"action": "queued", "workflow_job": self.JOB, "repository": {"full_name": "someone/else"}}), None)
        self.assertEqual(r["statusCode"], 200)
        self.assertEqual(client.calls, [])


SPOT, OWN_SHUTDOWN = "Server.SpotInstanceTermination", "Client.InstanceInitiatedShutdown"
# As on 2026-10-18: AWS took the host, and GitHub failed its job about ten minutes later.
LOST_AT, ENDED_AT = NOW - timedelta(minutes=19), NOW - timedelta(minutes=10)
HOST = "i-06f716994d281cf1a"


def ended_host(ec2, iid=HOST, repo=IMAGINE, state="terminated", reason=SPOT, at=LOST_AT):
    """One of `repo`'s hosts as EC2 lists it after it ended: `reason` None while EC2 has none yet."""
    host = instance(iid, repo, "1", 30, size="s")
    host["State"] = {"Name": state}
    if reason:
        host["StateReason"] = {"Code": reason, "Message": f"{reason}: ended"}
        host["StateTransitionReason"] = f"{'Service' if reason == SPOT else 'User'} initiated ({at:%Y-%m-%d %H:%M:%S} GMT)"
    ec2.instances.append(host)
    return host


def completion(job=501, run=900, attempt=1, name="gym", conclusion="failure", runner=HOST, ended=ENDED_AT, repo=IMAGINE):
    return {"repo": repo, "action": "completed", "workflow_job": {
        "id": job, "run_id": run, "run_attempt": attempt, "name": name, "conclusion": conclusion, "runner_name": runner,
        "completed_at": ended.strftime("%Y-%m-%dT%H:%M:%SZ")}}


class SpotRerunTests(unittest.TestCase):
    def app(self, run_status="in_progress", conclusion=None):
        app, ec2, *_ = load_app()
        app.github.run_info[900] = {"status": run_status, "conclusion": conclusion, "jobs": (501,)}
        return app, ec2

    def spot_metrics(self, app):
        return [(d["MetricName"], d["Dimensions"][0]["Value"]) for ns, data in app.fake_cloudwatch.metrics
                for d in data if d["MetricName"].startswith("Spot") and ns == "GitHubAppRunner"]

    def posts(self, app):
        return [c for c in app.github.calls if c[0] == "POST" and c[1].endswith("/rerun")]

    def state(self, app, key=(IMAGINE, "501")):
        return app.fake_dynamo.reruns[key]["state"]["S"]

    def reconcile(self, app):
        return app.handler({"reconcile": True}, None)

    def test_a_job_lost_with_its_spot_host_is_rerun_exactly_once_when_its_run_finishes(self):
        app, ec2 = self.app()
        ended_host(ec2)
        self.assertEqual(app.handler(completion(), None), {"repo": IMAGINE, "job": 501, "rerun": "spot"})
        self.assertEqual(self.spot_metrics(app), [("SpotLost", IMAGINE)])
        # GitHub refuses a rerun while the run's other jobs still run, so nothing is asked for yet.
        self.assertEqual(self.posts(app), [])
        self.reconcile(app)
        self.assertEqual(self.posts(app), [])
        app.github.run_info[900].update(status="completed", conclusion="failure")
        (result,) = [r for r in self.reconcile(app) if r["repo"] == IMAGINE]
        self.assertEqual(result["reruns"], {"rerun": 1})
        self.assertEqual(app.github.reruns, [(IMAGINE, 501, "PAT-IMAGINE")])
        self.assertEqual(self.spot_metrics(app), [("SpotLost", IMAGINE), ("SpotRerun", IMAGINE)])
        self.assertEqual(self.state(app), "rerun")
        # Later rounds, a redelivery of the same completion, and the rerun's own job (same run and name, a new id) lost
        # to another reclaimed host: none earns a second rerun.
        self.reconcile(app)
        self.assertEqual(app.handler(completion(), None)["rerun"], "already recorded")
        self.assertEqual(app.github.run_info[900]["jobs"], (1501,))
        ended_host(ec2, iid="i-0aaaaaaaaaaaaaaa1")
        self.assertEqual(app.handler(completion(job=1501, attempt=2, runner="i-0aaaaaaaaaaaaaaa1"), None)["rerun"],
                         "already rerun")
        self.reconcile(app)
        self.assertEqual(len(self.posts(app)), 1)
        self.assertEqual(self.spot_metrics(app), [("SpotLost", IMAGINE), ("SpotRerun", IMAGINE)])

    def test_a_lost_job_whose_run_already_finished_is_rerun_at_once(self):
        app, ec2 = self.app("completed", "failure")
        ended_host(ec2)
        self.assertEqual(app.handler(completion(conclusion="cancelled"), None)["rerun"], "rerun")
        self.assertEqual(app.github.reruns, [(IMAGINE, 501, "PAT-IMAGINE")])
        self.assertEqual(self.spot_metrics(app), [("SpotLost", IMAGINE), ("SpotRerun", IMAGINE)])

    def test_a_real_failure_is_never_rerun(self):
        # The host powered itself off after its job, as every host does: the failure is the job's own.
        app, ec2 = self.app("completed", "failure")
        ended_host(ec2, reason=OWN_SHUTDOWN, at=ENDED_AT + timedelta(seconds=20))
        self.assertEqual(app.handler(completion(), None)["rerun"], "not-spot")
        self.reconcile(app)
        self.assertEqual((self.posts(app), self.spot_metrics(app)), ([], []))
        # Terminated by the reaper (an API call) is not a spot loss either.
        ended_host(ec2, iid="i-0bbbbbbbbbbbbbbb1", reason="Client.UserInitiatedShutdown")
        self.assertEqual(app.handler(completion(job=601, name="lint", runner="i-0bbbbbbbbbbbbbbb1"), None)["rerun"], "not-spot")
        self.reconcile(app)
        self.assertEqual((self.posts(app), self.spot_metrics(app)), ([], []))

    def test_a_host_still_up_when_its_job_fails_is_judged_by_a_later_round(self):
        # The completion can come before EC2 has the host's state reason: decided later, never guessed.
        app, ec2 = self.app("completed", "failure")
        host = ended_host(ec2, state="running", reason=None)
        self.assertEqual(app.handler(completion(), None)["rerun"], "pending")
        self.reconcile(app)
        self.assertEqual(self.state(app), "pending")
        host.update(State={"Name": "terminated"}, StateReason={"Code": OWN_SHUTDOWN},
                    StateTransitionReason=f"User initiated ({ENDED_AT:%Y-%m-%d %H:%M:%S} GMT)")
        self.reconcile(app)
        self.assertEqual(self.state(app), "not-spot")
        self.assertEqual((self.posts(app), self.spot_metrics(app)), ([], []))
        # One EC2 never decides about is given up, not rerun.
        ended_host(ec2, iid="i-0ccccccccccccccc1", state="running", reason=None)
        app.handler(completion(job=701, name="e2e", runner="i-0ccccccccccccccc1"), None)
        app.now = lambda: NOW + app.DECIDE_WINDOW + timedelta(minutes=1)
        self.reconcile(app)
        self.assertEqual(self.state(app, (IMAGINE, "701")), "unknown")
        self.assertEqual(self.posts(app), [])

    def test_a_host_reclaimed_after_its_job_ended_keeps_the_jobs_result(self):
        app, ec2 = self.app("completed", "failure")
        ended_host(ec2, at=ENDED_AT + timedelta(seconds=30))
        self.assertEqual(app.handler(completion(), None)["rerun"], "not-spot")
        self.assertEqual((self.posts(app), self.spot_metrics(app)), ([], []))

    def test_a_spot_end_without_both_times_is_never_rerun(self):
        app, ec2 = self.app("completed", "failure")
        host = ended_host(ec2)
        host["StateTransitionReason"] = "Service initiated"
        self.assertEqual(app.handler(completion(), None)["rerun"], "not-spot")
        app2, ec2b = self.app("completed", "failure")
        ended_host(ec2b)
        event = completion(job=502)
        event["workflow_job"]["completed_at"] = None
        self.assertEqual(app2.handler(event, None)["rerun"], "not-spot")
        self.assertEqual((self.posts(app) + self.posts(app2), self.spot_metrics(app) + self.spot_metrics(app2)), ([], []))

    def test_success_and_jobs_our_hosts_did_not_run_record_nothing(self):
        app, ec2 = self.app("completed", "failure")
        ended_host(ec2)
        ended_host(ec2, iid="i-0ddddddddddddddd1", repo=DOLPHIN)
        self.assertEqual(app.handler(completion(conclusion="success"), None), {"ignored": "conclusion"})
        for runner in ("GitHub Actions 12", "i-0ddddddddddddddd1", "i-0eeeeeeeeeeeeeee1", None):
            self.assertEqual(app.handler(completion(runner=runner), None), {"ignored": "not our host"}, runner)
        self.assertEqual(app.fake_dynamo.reruns, {})
        self.assertEqual((self.posts(app), self.spot_metrics(app)), ([], []))

    def test_a_refused_rerun_is_retried_until_its_window_then_counted_as_failed(self):
        # Until the owner grants Actions write, GitHub answers 403: the loss is still seen and counted.
        app, ec2 = self.app("completed", "failure")
        app.github.rerun_refusal = 403
        ended_host(ec2)
        self.assertEqual(app.handler(completion(), None)["rerun"], "spot")
        self.reconcile(app)
        self.assertEqual(len(self.posts(app)), 2)
        app.now = lambda: NOW + app.RERUN_WINDOW + timedelta(minutes=1)
        self.reconcile(app)
        self.assertEqual(self.state(app), "failed")
        self.reconcile(app)
        self.assertEqual(len(self.posts(app)), 3)
        self.assertEqual(app.github.reruns, [])
        self.assertEqual(self.spot_metrics(app), [("SpotLost", IMAGINE), ("SpotRerunFailed", IMAGINE)])

    def test_a_rerun_whose_answer_was_lost_is_not_asked_for_again(self):
        app, ec2 = self.app("completed", "failure")
        app.github.rerun_lost = True
        ended_host(ec2)
        self.assertEqual(app.handler(completion(), None)["rerun"], "spot")
        self.reconcile(app)   # the run's attempt has moved on: the call worked
        self.assertEqual(self.state(app), "rerun")
        self.reconcile(app)
        self.assertEqual(len(self.posts(app)), 1)
        self.assertEqual(self.spot_metrics(app), [("SpotLost", IMAGINE), ("SpotRerun", IMAGINE)])

    def test_a_run_someone_else_reran_or_cancelled_is_left_alone(self):
        app, ec2 = self.app("completed", "cancelled")
        ended_host(ec2)
        self.assertEqual(app.handler(completion(), None)["rerun"], "superseded")
        # A person reran this job: its newer execution (1511) replaced it among the run's latest.
        app.github.run_info[901] = {"status": "in_progress", "run_attempt": 2, "jobs": (1511,)}
        app.handler(completion(job=511, run=901), None)
        self.assertEqual(self.state(app, (IMAGINE, "511")), "superseded")
        self.assertEqual(self.posts(app), [])
        self.assertEqual(self.spot_metrics(app), [("SpotLost", IMAGINE), ("SpotLost", IMAGINE)])

    def test_a_later_attempt_lost_to_spot_after_a_real_failure_is_still_rerun_once(self):
        # Attempt 1 failed on its own and a person reran it; attempt 2 lost its host. That job has had no automatic rerun.
        app, ec2 = self.app("completed", "failure")
        ended_host(ec2, reason=OWN_SHUTDOWN, at=ENDED_AT + timedelta(seconds=20))
        self.assertEqual(app.handler(completion(), None)["rerun"], "not-spot")
        app.github.run_info[900].update(run_attempt=2, jobs=(501, 502))
        ended_host(ec2, iid="i-0fffffffffffffff1")
        self.assertEqual(app.handler(completion(job=502, attempt=2, runner="i-0fffffffffffffff1"), None)["rerun"], "rerun")
        self.assertEqual(app.github.reruns, [(IMAGINE, 502, "PAT-IMAGINE")])

    def test_two_jobs_lost_in_one_run_are_each_rerun_once(self):
        # Rerunning the first moves the run to a new attempt; the second was not part of that rerun and still needs its
        # own, once the new attempt has finished. Both share a display name, which must not merge them.
        app, ec2 = self.app("in_progress")
        app.github.run_info[900]["jobs"] = (501, 503)
        ended_host(ec2)
        ended_host(ec2, iid="i-0aaaaaaaaaaaaaaa2")
        app.handler(completion(job=501, name="test"), None)
        app.handler(completion(job=503, name="test", runner="i-0aaaaaaaaaaaaaaa2"), None)
        self.assertEqual(sorted(k for _, k in app.fake_dynamo.reruns), ["501", "503"])
        app.github.run_info[900].update(status="completed", conclusion="failure")
        self.reconcile(app)
        self.assertEqual([j for _, j, _ in app.github.reruns], [501], "the run's next attempt is running: 503 waits")
        self.assertEqual((self.state(app, (IMAGINE, "501")), self.state(app, (IMAGINE, "503"))), ("rerun", "spot"))
        app.github.run_info[900].update(status="completed", conclusion="failure")
        self.reconcile(app)
        self.assertEqual([j for _, j, _ in app.github.reruns], [501, 503])
        self.assertEqual(self.state(app, (IMAGINE, "503")), "rerun")
        self.reconcile(app)
        self.assertEqual(len(self.posts(app)), 2)
        self.assertEqual(self.spot_metrics(app), [("SpotLost", IMAGINE)] * 2 + [("SpotRerun", IMAGINE)] * 2)
        # A same-named job of the first attempt failing later is its own job, not a rerun of one.
        ended_host(ec2, iid="i-0aaaaaaaaaaaaaaa3")
        app.github.run_info[900].update(jobs=(1501, 1503, 505), status="completed", conclusion="failure")
        self.assertEqual(app.handler(completion(job=505, name="test", runner="i-0aaaaaaaaaaaaaaa3"), None)["rerun"], "rerun")

    def test_the_rerun_record_is_bounded_in_time(self):
        app, ec2 = self.app()
        ended_host(ec2)
        app.handler(completion(), None)
        record = app.fake_dynamo.reruns[(IMAGINE, "501")]
        self.assertEqual(int(record["ttl"]["N"]), int(NOW.timestamp()) + 7 * 86400)
        self.assertEqual(record["instance"]["S"], HOST)


class WiringTests(unittest.TestCase):
    def test_the_sweep_runs_every_minute_among_the_deliveries_and_may_only_call_them(self):
        target = APP_TF.split('resource "aws_cloudwatch_event_target" "runner_app_sweep"', 1)[1].split("\n}", 1)[0]
        self.assertIn("aws_cloudwatch_event_rule.runner_app_tick[0].name", target)
        self.assertIn("aws_lambda_function.runner_app[0].arn", target)
        self.assertIn("jsonencode({ sweep = true })", target)
        self.assertIn('resource "aws_lambda_permission" "runner_app_sweep"', APP_TF)
        stmt = APP_TF.split('Sid      = "HandJobsToDeliveries"', 1)[1].split("\n      },", 1)[0]
        self.assertRegex(stmt, r'Action   = "lambda:InvokeFunction"\n\s+Resource = "arn:aws:lambda:us-west-1:[^"]+:function:github-app-runner"\n?$')
        function = APP_TF.split('resource "aws_lambda_function" "runner_app"', 1)[1].split("\n}", 1)[0]
        self.assertIn('function_name    = "github-app-runner"', function)
        self.assertIn("aws_cloudwatch_metric_alarm.app_runner_waiting_with_room,", APP_TF.split("runner_stall_alarm_arns", 1)[1][:900])

    def test_spot_reruns_have_their_own_table_and_a_grant_on_it_alone(self):
        stmt = APP_TF.split('Sid      = "SpotReruns"', 1)[1].split("\n      },", 1)[0]
        self.assertIn('Action   = ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]', stmt)
        self.assertIn("Resource = aws_dynamodb_table.runner_app_reruns[0].arn", stmt)
        self.assertIn("RERUNS_TABLE      = aws_dynamodb_table.runner_app_reruns[0].name", APP_TF)
        table = re.search(r'resource "aws_dynamodb_table" "runner_app_reruns" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('name         = "github-app-runner-reruns"', table)
        self.assertRegex(table, r'ttl \{\s*attribute_name = "ttl"\s*enabled\s*= true')
        # Rerun detection reads instances by id, which the controller could already do.
        self.assertIn('Action    = ["ec2:DescribeInstances", "ec2:DescribeImages"]', APP_TF)

    def test_the_image_statement_matches_how_iam_sees_canonical_images(self):
        # Live: ami-0150109d3dd43737d is OwnerId 099720109477 with ImageOwnerAlias "amazon",
        # and RunInstances was refused on it until "amazon" was allowed.
        stmt = APP_TF.split('Sid      = "LaunchCanonicalImagesOnly"', 1)[1].split("\n      },", 1)[0]
        self.assertIn('"ec2:Owner" = [local.runner_app_ami_owner, "amazon"]', stmt)

    def test_the_controller_may_create_the_spot_request_every_launch_needs(self):
        # Every launch is spot; RunInstances then also authorizes a spot-instances-request.
        # Missing it made every launch UnauthorizedOperation on the first real job.
        stmt = APP_TF.split('Sid      = "LaunchAppSpotRequest"', 1)[1].split("},", 1)[0]
        self.assertIn('Action   = "ec2:RunInstances"', stmt)
        self.assertIn("spot-instances-request/*", stmt)
        self.assertIn("'MarketType': 'spot'", (ROOT / "runner-app" / "app_runner.py").read_text())

    def test_the_controller_has_room_beyond_its_first_measured_memory(self):
        block = APP_TF.split('resource "aws_lambda_function" "runner_app"', 1)[1].split("\n}\n", 1)[0]
        self.assertRegex(block, r"memory_size\s*=\s*256", "104 of 128 MB was used by an empty reconcile")

    def test_pools_are_x86_only_and_diversified(self):
        sizes = re.search(r"runner_app_sizes = \{(.*?)\n  \}", APP_TF, re.S).group(1)
        for size, types_ in re.findall(r"(\w+)\s*=\s*\[([^\]]+)\]", sizes):
            names = re.findall(r'"([^"]+)"', types_)
            self.assertGreaterEqual(len({n.split(".")[0] for n in names}), 4, size)
            self.assertFalse([n for n in names if re.match(r"^[a-z]\d+g", n)], f"{size} includes arm64 (Graviton)")
            self.assertFalse([n for n in names if "metal" in n], size)

    def test_served_repos_match_their_tokens_and_the_front(self):
        served = set(re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*\{ label', APP_TF, re.M))
        tokens = set(re.findall(r'"([^"]+/[^"]+)"', re.search(r"runner_extra_repos = \[([^\]]+)\]", REPOS_TF).group(1)))
        self.assertEqual(served - tokens, {"dolphin-labs-hq/dolphin-business", "dolphin-labs-hq/dolphin-cloud"})
        self.assertLessEqual(tokens, served)
        # The front forwards only what the controller serves: a repo whose token gate is off is out of both.
        self.assertIn("APP_REPOS           = jsonencode(keys(local.runner_app_config))", FRONT_TF)

    def test_only_hooks_made_with_a_pat_read_one(self):
        # Every plan reads each PAT in the set, so a PAT no provider uses would fail every plan once it is retired.
        eph = re.search(r'ephemeral "aws_secretsmanager_secret_version" "runner_repo_pat" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("toset(local.runner_app_pat_hook_repos)", eph)
        pat_hooks = re.search(r"runner_app_pat_hook_repos = \[.*?\n  \]", APP_TF, re.S).group()
        self.assertIn('!contains(["dolphin-labs-hq", "ejc3"], split("/", r)[0])', pat_hooks)
        used = set(re.findall(r'runner_repo_pat\["([^"]+)"\]\.secret_string', APP_TF))
        self.assertEqual(used, {COLTON})

    def test_imagine_runaway_alarm_is_a_backstop_past_what_its_bucket_allows_in_a_day(self):
        # The bucket enforces Imagine's spend; this alarm, on the controller's own vCPU count, catches the bucket's
        # arithmetic going wrong: every hour of a day above what the bucket can let out in one.
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "imagine_runner_hours_daily" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("period              = 3600", alarm)
        self.assertIn("evaluation_periods  = 24", alarm)
        self.assertIn("datapoints_to_alarm = 20", alarm, "one quiet hour must not clear it")
        self.assertIn('statistic           = "Average"', alarm)
        self.assertIn("threshold           = local.imagine_runner_alarm_vcpus", alarm)

    def test_the_controllers_environment_leaves_out_the_alarm_only_fields(self):
        # Lambda's environment is capped at 4 KB in all; peak_max and peak_max_vcpus are read by the alarms alone.
        self.assertIn('REPOS             = jsonencode({ for repo, c in local.runner_app_config : repo => { for k, v in c : k => v '
                      'if !contains(["peak_max", "peak_max_vcpus", "sizes", "vcpus"], k) } })', APP_TF)
        self.assertIn('REPO_SHARED       = jsonencode({ sizes = local.runner_app_sizes, vcpus = local.runner_app_size_vcpus })',
                      APP_TF)
        self.assertNotIn("peak_max", (ROOT / "runner-app" / "app_runner.py").read_text())

    def test_shared_settings_arrive_once_and_reach_every_repo(self):
        app = load_app()[0]
        slim = {repo: {k: v for k, v in cfg.items() if k not in ("sizes", "vcpus")} for repo, cfg in REPOS.items()}
        shared = {"sizes": REPOS[COLTON]["sizes"], "vcpus": REPOS[COLTON]["vcpus"]}
        with mock.patch.dict(os.environ, {"REPOS": json.dumps(slim), "REPO_SHARED": json.dumps(shared)}):
            repos, _ = app.config()
        for repo in REPOS:
            # Plus `sq`, which config() derives from `s` (test_the_small_landing_lane_is_s_hosts_launched_in_lqs_turn).
            self.assertEqual(repos[repo]["sizes"], {**shared["sizes"], "sq": shared["sizes"]["s"],
                                                    "sp": shared["sizes"]["s"]}, repo)
            self.assertEqual(repos[repo]["vcpus"], {**shared["vcpus"], "sq": shared["vcpus"]["s"],
                                                    "sp": shared["vcpus"]["s"]}, repo)

    def test_repos_that_share_a_label_still_get_their_own_alarm(self):
        # CloudWatch alarm names are unique per region: two repos named after one label would be
        # one alarm that each apply rewrites for the other repo, so one cap would go unwatched.
        rows = re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*\{ label = "([^"]+)", max = \d+(?:, max_vcpus = \d+)?(?:, throttled_max = \d+)?(?:, throttled_max_vcpus = \d+)?(?:, image = "[^"]+")?(?:, alarm = "([^"]+)")? \}', APP_TF, re.M)
        served = re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*\{ label', APP_TF, re.M)
        self.assertEqual([repo for repo, _, _ in rows], served, "every served repo's row must parse")
        names = [alarm or label for _, label, alarm in rows]
        self.assertEqual(len(names), len(set(names)), names)
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "too_many_app_runners_per_repo" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('alarm_name          = "too-many-app-runners-${try(local.runner_app_repos[each.key].alarm, each.value.label)}"', alarm)

    def test_every_served_repo_has_a_hook_made_with_its_own_token(self):
        # A controller token is limited to one repo, so a hook made through another repo's
        # provider alias fails at apply, and without a hook the repo waits for the reconcile.
        served = re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*\{ label', APP_TF, re.M)
        hooks = re.findall(r'resource "github_repository_webhook" "\w+" \{.*?\n\}', APP_TF, re.S)
        expansion = next(h for h in hooks if '"runner_app_dolphin_pool_expansion"' in h)
        self.assertIn('toset(keys(local.dolphin_runner_pool_expansion_active))', expansion)
        self.assertIn('provider   = github.dolphin_labs', expansion)
        self.assertIn('repository = split("/", each.key)[1]', expansion)
        self.assertIn('events     = ["workflow_job"]', expansion)
        hooks.remove(expansion)
        served = [r for r in served if r not in ("dolphin-labs-hq/dolphin-business", "dolphin-labs-hq/dolphin-cloud")]
        self.assertEqual(len(hooks), len(served))
        for repo in served:
            owner, name = repo.split("/")
            hook = [h for h in hooks if 'repository = "%s"' % name in h]
            self.assertEqual(len(hook), 1, repo)
            alias = re.search(r"provider   = github\.(\w+)", hook[0]).group(1)
            provider = (re.search(r'provider "github" \{\n  alias = "%s"\n.*?\n\}' % alias, APP_TF, re.S) or
                        re.search(r'provider "github" \{\n  alias = "%s"\n.*?\n\}' % alias, AGENTS_MD_TF, re.S)).group()
            self.assertIn('owner = "%s"' % owner, provider, repo)
            if owner in ("dolphin-labs-hq", "ejc3"):
                # Managed as the administration agent's GitHub App, so the repos' controller PATs can be retired. For an
                # ejc3 repo that is also what keeps it off the default provider, whose token is limited to ejc3/fcvm.
                # One provider per owner: ejc3's is agents-md.tf's (the same app and installation).
                if owner == "ejc3":
                    self.assertEqual(alias, "agents_md", repo)
                    provider = re.search(r'provider "github" \{\n  alias = "agents_md"\n.*?\n\}', AGENTS_MD_TF, re.S).group()
                    self.assertIn('installation_id = tostring(local.agents_md_github_app.installations["ejc3"])', provider)
                else:
                    self.assertEqual(alias, "dolphin_labs", repo)
                    self.assertIn('installation_id = tostring(local.github_app_admin.installations["%s"])' % owner, provider, repo)
                self.assertIn("app_auth", provider, repo)
                self.assertNotIn("runner_repo_pat", provider, repo)
                self.assertNotIn("github_webhook_admin_pat", provider, repo)
            else:
                self.assertIn('runner_repo_pat["%s"].secret_string' % repo, provider, repo)
            self.assertIn('events     = ["workflow_job"]', hook[0])

    def test_security_group_has_no_inbound_and_deliveries_run_ten_at_a_time(self):
        sg = re.search(r'resource "aws_security_group" "runner_app" \{.*?\n\}', APP_TF, re.S).group()
        self.assertNotIn("ingress", sg)
        # #1401: deliveries in parallel, bounded; the decision lock (ParallelDeliveryTests) keeps the caps.
        fn = re.search(r'resource "aws_lambda_function" "runner_app" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("reserved_concurrent_executions = 10\n", fn)

    def test_controller_touches_only_app_runners(self):
        policy = re.search(r'resource "aws_iam_role_policy" "runner_app_lambda" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('"aws:ResourceTag/Role" = "github-app-runner"', policy)
        self.assertNotIn('"aws:ResourceTag/Role" = "github-runner"\n', policy.split("TerminateAppRunnersOnly")[1].split("}")[0])
        self.assertIn('"ec2:Owner" = [local.runner_app_ami_owner, "amazon"]', policy)
        self.assertNotRegex(policy, r'Action\s*=\s*"ec2:\*"')
        self.assertIn("aws_secretsmanager_secret.github_runner_repo_pat[repo].arn", policy)
        # fcvm's bootstrap credentials share the path and Role tag: only Fleet tells them apart.
        for sid, key in (("DeleteBrokeredCredentialOnly", "aws:ResourceTag/Fleet"),
                         ("BrokerInstanceBoundBootstrapCredential", "aws:RequestTag/Fleet")):
            block = policy.split('Sid      = "%s"' % sid, 1)[1].split("},\n      {", 1)[0]
            self.assertIn('"%s" = "github-app-runner"' % key, block, sid)

    def test_app_hosts_get_their_own_role_that_reads_only_their_own_credential(self):
        """App runners run outside code; fcvm's github-runner-role can write security records
        and describe the fleet's ENIs. The app role's only Allow is the host's own credential."""
        policy = re.search(r'resource "aws_iam_role_policy" "runner_app_instance" \{.*?\n\}', APP_TF, re.S).group()
        allows = re.findall(r'Effect\s*=\s*"Allow"\s*\n\s*Action\s*=\s*(\[[^\]]*\]|"[^"]*")', policy)
        self.assertEqual(allows, ['["ssm:GetParameter", "ssm:DeleteParameter"]'], allows)
        allow = policy.split('Sid      = "ConsumeOwnBootstrapCredential"', 1)[1].split("},\n      {", 1)[0]
        self.assertIn("parameter/github-runner/bootstrap/*", allow)
        self.assertIn('"ssm:resourceTag/InstanceArn" = "$${ec2:SourceInstanceARN}"', allow)
        self.assertIn('"ec2:SourceInstanceARN" = "false"', allow)
        self.assertIn("DenyOtherBootstrapCredentials", policy)
        self.assertIn("DenyEveryOtherParameterPayload", policy)
        self.assertNotRegex(policy, r"s3:|ec2:Describe|ssm:\*|\"\*\"\s*\n\s*Resource", "no S3, EC2 or wildcard actions")
        attachments = re.findall(r'resource "aws_iam_role_policy_attachment" "[^"]+" \{[^}]*runner_app_instance', APP_TF)
        self.assertEqual(attachments, [], "no managed policies on the app runner role")
        profile = re.search(r'resource "aws_iam_instance_profile" "runner_app" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("role  = aws_iam_role.runner_app_instance[0].name", profile)

    def test_controller_launches_and_passes_only_the_app_role(self):
        policy = re.search(r'resource "aws_iam_role_policy" "runner_app_lambda" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('"ec2:InstanceProfile" = aws_iam_instance_profile.runner_app[0].arn', policy)
        passrole = policy.split('Action   = "iam:PassRole"', 1)[1].split("}\n      },", 1)[0]
        self.assertIn("Resource = [aws_iam_role.runner_app_instance[0].arn, aws_iam_role.runner_app_dolphin_labs[0].arn]", passrole)
        self.assertIn('"iam:PassedToService" = "ec2.amazonaws.com"', passrole)
        self.assertIn("NotResource = [aws_iam_role.runner_app_instance[0].arn, aws_iam_role.runner_app_dolphin_labs[0].arn]", policy)
        own = policy.split('Sid      = "LaunchDolphinLabsInstance"', 1)[1].split("},\n      {", 1)[0]
        self.assertIn('"aws:RequestTag/Repo" = local.dolphin_labs_ci_store_repo', own)
        self.assertIn('"ec2:InstanceProfile" = aws_iam_instance_profile.runner_app_dolphin_labs[0].arn', own)
        self.assertEqual(policy.count("runner_app_dolphin_labs[0].arn }"), 1, "its profile only with its repository's tag")
        self.assertNotIn("aws_iam_role.runner[0]", APP_TF, "fcvm's runner role must not reach app hosts")
        self.assertNotIn("aws_iam_instance_profile.runner[0]", APP_TF)
        self.assertIn("INSTANCE_PROFILE  = aws_iam_instance_profile.runner_app[0].name", APP_TF)

    def test_each_repo_alarms_above_its_own_cap(self):
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "too_many_app_runners_per_repo" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("for_each            = var.enable_github_runner ? local.runner_app_config : {}", alarm)
        self.assertIn("threshold           = each.value.peak_max", alarm)
        self.assertIn('metric_name         = "LiveRunners"', alarm)
        self.assertIn("dimensions          = { Repo = each.key }", alarm)
        self.assertIn("'Dimensions': [{'Name': 'Repo', 'Value': r['repo']}]", APP.read_text(),
                      "the controller must publish the per-repo series this alarm reads")


def vcpu_cfg(max_vcpus=192, max_hosts=24):
    """Imagine's config as runner-app.tf passes it: a vCPU cap with a host-count backstop."""
    return dict(REPOS[IMAGINE], max=max_hosts, max_vcpus=max_vcpus)


def hosts(repo, sizes, first=0):
    """Listed hosts of these sizes, tagged by Size only (as hosts launched before the Vcpus tag)."""
    return [instance(f"i-{repo.split('/')[1]}-{first + n}", repo, str(9000 + first + n), 5, size=size)
            for n, size in enumerate(sizes)]


def old_claim(app, repo, job, nonce):
    """A claim made before claims recorded vCPUs: repo, job and nonce only."""
    t = int(NOW.timestamp())
    app.fake_dynamo.items[(repo, job)] = {"repo": {"S": repo}, "job": {"S": job}, "nonce": {"S": nonce},
                                          "expires_at": {"N": str(t + 600)}, "ttl": {"N": str(t + 86400)}}


class VcpuCapTests(unittest.TestCase):
    """A repo with `max_vcpus` (Imagine) waits when the vCPUs in use plus the job's own would pass it; `max` stays as a
    host-count backstop; a repo without `max_vcpus` is capped by hosts alone, exactly as before."""

    def ensure(self, app, cfg, job, size, live=None):
        app.LISTINGS.clear()   # as an invocation of its own
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            outcome, _ = app.ensure_runner(IMAGINE, cfg, SUBNETS, "PAT", str(job), size, list(live or []))
        return outcome, out.getvalue()

    def launched_tags(self, ec2):
        return [{t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]} for kw in ec2.launched]

    def test_at_the_vcpu_cap_an_s_job_waits_and_launches_while_its_room_is_left(self):
        app, ec2, *_ = load_app()
        cfg = vcpu_cfg()
        ec2.instances += hosts(IMAGINE, ["l"] * 5 + ["s"] * 3)          # 160 + 24 = 184 of 192: 8 left, room for one s
        self.assertEqual(self.ensure(app, cfg, 1, "s")[0], "launched", "8 vCPUs left fit an s host exactly")
        outcome, log = self.ensure(app, cfg, 2, "s")                     # 192 of 192 in use: nothing left
        self.assertEqual(outcome, "cap", "at the vCPU cap (9 hosts, under the host backstop) an s job waits")
        self.assertIn("at its cap of 192 vCPUs (192 in use, an s runner needs 8); job 2 waits", log)
        self.assertEqual(len(ec2.launched), 1)

    def test_an_l_job_waits_when_only_s_sized_room_is_left(self):
        app, ec2, *_ = load_app()
        cfg = vcpu_cfg()
        ec2.instances += hosts(IMAGINE, ["l"] * 5 + ["s"])               # 168 of 192: 24 left, under an l's 32
        outcome, log = self.ensure(app, cfg, 1, "l")
        self.assertEqual(outcome, "cap")
        self.assertIn("(168 in use, an l runner needs 32)", log)
        self.assertEqual(ec2.launched, [])
        self.assertEqual(self.ensure(app, cfg, 2, "s")[0], "launched", "the same room still fits an s host")
        self.assertEqual([t["Size"] for t in self.launched_tags(ec2)], ["s"])

    def test_launches_the_listing_has_not_caught_up_with_count_their_own_size(self):
        # Separate deliveries, each before EC2 lists any of the earlier launches: only the claims stand for them, and
        # each must count its own host's vCPUs (not one slot, and not the largest size).
        app, ec2, *_ = load_app()
        ec2.listing_lags = True
        cfg = vcpu_cfg()
        for job, size in enumerate(["l"] * 5 + ["s"] * 3):                # 184 vCPUs claimed, none listed
            self.assertEqual(self.ensure(app, cfg, job, size)[0], "launched", (job, size))
        self.assertEqual(sorted(int(item["vcpus"]["N"]) for item in app.fake_dynamo.items.values()), [8] * 3 + [32] * 5,
                         "each claim records the vCPUs of the host it launches")
        outcome, log = self.ensure(app, cfg, 100, "l")
        self.assertEqual(outcome, "cap", "five l and three s claims are 184 vCPUs: an l does not fit")
        self.assertIn("(184 in use, an l runner needs 32)", log)
        self.assertEqual(self.ensure(app, cfg, 101, "s")[0], "launched", "an s does: claims count their size, not the largest")
        self.assertEqual(self.ensure(app, cfg, 102, "s")[0], "cap")
        self.assertEqual(len(ec2.launched), 9)

    def test_a_claim_made_before_claims_recorded_vcpus_counts_as_the_largest_size(self):
        app, ec2, *_ = load_app()
        cfg = vcpu_cfg()
        ec2.instances += hosts(IMAGINE, ["s"] * 7)                        # 56
        old_claim(app, IMAGINE, "500", "aaaa")                            # 64 each, as xl: 184 in all
        old_claim(app, IMAGINE, "501", "bbbb")
        outcome, log = self.ensure(app, cfg, 1, "l")
        self.assertEqual(outcome, "cap", "counted as s (72 in use) an l would launch; as the largest it must wait")
        self.assertIn("(184 in use, an l runner needs 32)", log)
        self.assertEqual(self.ensure(app, cfg, 2, "s")[0], "launched")
        self.assertEqual(self.ensure(app, cfg, 3, "s")[0], "cap")

    def test_a_repo_without_max_vcpus_is_capped_by_hosts_alone(self):
        # Colton has no vCPU cap: two xl hosts (128 vCPUs) and an xl job launch, as before, up to its 3 hosts. Its
        # launch still records its vCPUs (the host's Vcpus tag and its claim), which the LiveVcpus metric counts.
        app, ec2, *_ = load_app()
        cfg = REPOS[COLTON]
        ec2.instances += hosts(COLTON, ["xl", "xl"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            first, _ = app.ensure_runner(COLTON, cfg, SUBNETS, "PAT", "1", "xl", [])
            (item,) = app.fake_dynamo.items.values()   # the next check sees this launch listed and releases its claim
            second, _ = app.ensure_runner(COLTON, cfg, SUBNETS, "PAT", "2", "s", [])
        self.assertEqual((first, second), ("launched", "cap"))
        self.assertIn("at its cap of 3 runners; job 2 waits", out.getvalue())
        self.assertNotIn("vCPUs", out.getvalue())
        (tags,) = self.launched_tags(ec2)
        self.assertEqual((tags["Size"], tags["Vcpus"]), ("xl", "64"))
        self.assertEqual(item["vcpus"], {"N": "64"})

    def test_the_host_backstop_holds_under_a_vcpu_cap(self):
        app, ec2, *_ = load_app()
        cfg = vcpu_cfg(max_vcpus=192, max_hosts=3)
        ec2.instances += hosts(IMAGINE, ["s", "s"])                       # 16 of 192 vCPUs, 2 of 3 hosts
        self.assertEqual(self.ensure(app, cfg, 1, "s")[0], "launched")
        (item,) = app.fake_dynamo.items.values()
        self.assertEqual(item["vcpus"], {"N": "8"}, "the claim records its host's vCPUs")
        outcome, log = self.ensure(app, cfg, 2, "s")                     # 24 of 192 vCPUs, 3 of 3 hosts
        self.assertEqual(outcome, "cap", "176 vCPUs are free, but the host backstop is reached")
        self.assertIn("at its cap of 3 runners; job 2 waits", log)

    def test_a_host_counts_by_its_vcpus_tag_then_its_size_then_as_the_largest(self):
        app, *_ = load_app()
        cfg = vcpu_cfg()
        tagged = instance("i-t", IMAGINE, "1", 1, size="s")
        tagged["Tags"].append({"Key": "Vcpus", "Value": "12"})
        bare = instance("i-b", IMAGINE, "2", 1)
        bare["Tags"] = [t for t in bare["Tags"] if t["Key"] != "Size"]
        self.assertEqual([app.host_vcpus(i, cfg) for i in (tagged, instance("i-l", IMAGINE, "3", 1, size="l"), bare)],
                         [12, 32, 64])

    def test_each_repos_live_vcpus_are_published_next_to_its_host_count(self):
        app, ec2, *_ = load_app()
        busy = hosts(IMAGINE, ["l", "s", "s"])
        ec2.instances += busy
        app.github.runners[IMAGINE] = {i["InstanceId"]: {"id": n, "name": i["InstanceId"], "busy": True, "status": "online",
                                                         "labels": [{"name": "imagine"}]} for n, i in enumerate(busy)}
        app.handler({"reconcile": True}, None)
        _, data = app.fake_cloudwatch.metrics[-1]
        vcpus = {d["Dimensions"][0]["Value"]: d["Value"] for d in data if d["MetricName"] == "LiveVcpus"}
        self.assertEqual(vcpus, {COLTON: 0, DOLPHIN: 0, IMAGINE: 48})
        self.assertEqual({d["Unit"] for d in data if d["MetricName"] == "LiveVcpus"}, {"Count"})


class VcpuCapTerraformTests(unittest.TestCase):
    def test_imagine_throttles_to_8_hosts_bursts_to_its_backstop_and_colton_is_unchanged(self):
        rows = dict(re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*(\{ label[^\n]*\})', APP_TF, re.M))
        self.assertEqual(rows[IMAGINE], '{ label = "imagine", max = 64, throttled_max = 8, image = "imagine-runner" }')
        self.assertEqual(rows[COLTON], '{ label = "cc-games", max = 8, image = "colton-games-runner" }')
        self.assertEqual(rows[DOLPHIN], '{ label = "dolphin", max = 128, throttled_max = 8, image = "dolphin-labs-runner" }')
        self.assertEqual([r for r, row in rows.items() if "max_vcpus" in row], [])
        config = re.search(r"runner_app_config = \{.*?\n  \}", APP_TF, re.S).group()
        self.assertIn("max_vcpus  = try(c.max_vcpus, null)", config)
        self.assertIn("vcpus      = local.runner_app_size_vcpus", config)

    def test_the_vcpu_map_has_every_size_and_matches_every_type_listed_under_it(self):
        vcpus = dict((k, int(v)) for k, v in re.findall(r"(\w+) = (\d+)", re.search(r"runner_app_size_vcpus = \{([^}]*)\}", APP_TF).group(1)))
        sizes = re.search(r"runner_app_sizes = \{(.*?)\n  \}", APP_TF, re.S).group(1)
        listed = {size: re.findall(r'"([^"]+)"', types_) for size, types_ in re.findall(r"(\w+)\s*=\s*\[([^\]]+)\]", sizes)}
        self.assertEqual(set(vcpus), set(listed))
        for size, names in listed.items():
            for name in names:
                self.assertEqual(4 * int(re.search(r"\.(\d+)xlarge$", name).group(1)), vcpus[size], name)
        fn = re.search(r'resource "aws_lambda_function" "runner_app" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("precondition {", fn, "a plan refuses a type whose vCPUs differ from its size's")
        self.assertIn('== lookup(local.runner_app_size_vcpus, size, 0)', fn)

    def test_a_host_may_be_tagged_with_its_vcpus_at_launch(self):
        policy = re.search(r'resource "aws_iam_role_policy" "runner_app_lambda" \{.*?\n\}', APP_TF, re.S).group()
        keys = re.findall(r'"([^"]+)"', re.search(r'"aws:TagKeys" = \[([^\]]+)\]', policy).group(1))
        self.assertEqual(keys, ["Name", "Role", "Repo", "Size", "Vcpus", "JobId", "InspectorEc2Exclusion", "RunnerGroup"])

    def test_dolphin_labs_alarm_peak_carries_its_one_production_host(self):
        # The production host (prod-l, an l) launches outside the repo's vCPU ceilings, so 8 xl plus it is 544:
        # the alarm peak adds it for this one repo while the pool is active, and admission limits do not change.
        self.assertIn('+ (repo == "dolphin-labs-hq/dolphin-labs" && local.dolphin_runner_pool_active ? local.runner_app_size_vcpus.l : 0)', APP_TF)
        self.assertIn("cfg['vcpus'] = {**cfg['vcpus'], PROD_SIZE: cfg['vcpus']['l']}", APP.read_text())
        self.assertIn('"peak_max", "peak_max_vcpus", "sizes", "vcpus"', APP_TF, "peak_max_vcpus never reaches the controller")

    def test_each_vcpu_capped_repo_alarms_above_its_vcpu_cap(self):
        self.assertIn("runner_app_vcpu_capped = { for repo, c in local.runner_app_config : repo => c if c.peak_max_vcpus != null }", APP_TF)
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "too_many_app_runner_vcpus_per_repo" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("for_each            = var.enable_github_runner ? local.runner_app_vcpu_capped : {}", alarm)
        self.assertIn('alarm_name          = "too-many-app-runner-vcpus-${try(local.runner_app_repos[each.key].alarm, each.value.label)}"', alarm)
        self.assertIn("threshold           = each.value.peak_max_vcpus", alarm)
        self.assertIn('metric_name         = "LiveVcpus"', alarm)
        self.assertIn("dimensions          = { Repo = each.key }", alarm)
        self.assertIn('statistic           = "Maximum"', alarm)
        self.assertIn("'MetricName': 'LiveVcpus', 'Dimensions': [{'Name': 'Repo', 'Value': r['repo']}]", APP.read_text())
        # The host alarms stay: the combined one sums the most hosts each repo may hold in any mode.
        self.assertIn("runner_app_max_total = sum([for c in values(local.runner_app_config) : c.peak_max])", APP_TF)
        combined = re.search(r'resource "aws_cloudwatch_metric_alarm" "too_many_app_runners" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn("threshold           = local.runner_app_max_total", combined)
        self.assertIn('metric_name         = "LiveRunners"', combined)

    def test_imagines_spend_alarm_counts_vcpus_past_its_buckets_daily_most(self):
        # $50 a day with two days banked lets out at most $150 in a day: 285 vCPUs all day at the cheapest region's price,
        # Ohio's $0.022 per vCPU-hour (at a dearer one the alarm would fire on hours the bucket allows); the hosts running
        # when it throttles add 3 h of 512 vCPUs, 64 averaged over the day. 349.
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "imagine_runner_hours_daily" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('metric_name         = "LiveVcpus"', alarm)
        local = re.search(r"imagine_runner_alarm_vcpus = \((.*?)\n  \)", APP_TF, re.S).group(1)
        self.assertIn("ceil(local.runner_budget.imagine.daily_usd * (1 + local.runner_budget.imagine.capacity_days) / 24 / min(local.runner_cost.vcpu_hour_usd, "
                      "[for c in values(local.runner_cost.regions) : c[0]]...))", local)
        self.assertIn("+ ceil(local.runner_budget.imagine.burst_max_vcpus * 3 / 24)", local)
        import math
        self.assertEqual(math.ceil(50 * (1 + 2) / 24 / 0.022) + math.ceil(512 * 3 / 24), 349)
        self.assertIn('dimensions          = { Repo = "ejc3/imagine" }', alarm)
        self.assertIn('statistic           = "Average"', alarm)


# ---------------------------------------------------------------- budget buckets
FILMS = "dolphin-labs-hq/dolphin-films"
# runner-app.tf's runner_budget_defaults, as BUDGET_GROUPS carries them to the controller.
GROUP = {"daily_usd": 50, "capacity_days": 2, "burst_max": 64, "burst_max_vcpus": 512, "lookahead_hours": 2,
         "reserve_fraction": 0.15, "resume_fraction": 0.30}
# Each repo's config as runner-app.tf passes it once the budget groups exist. Colton is in no group, as there.
BUDGET_REPOS = {
    COLTON: dict(REPOS[COLTON], budget_group="", throttled_max=3, throttled_max_vcpus=None),
    DOLPHIN: dict(REPOS[DOLPHIN], max=64, budget_group="dolphin", throttled_max=8, throttled_max_vcpus=None),
    FILMS: dict(REPOS[DOLPHIN], max=64, budget_group="dolphin", throttled_max=2, throttled_max_vcpus=None,
                pat_secret=f"github-runner/repo-pat/{FILMS}"),
    IMAGINE: dict(REPOS[IMAGINE], max=64, budget_group="imagine", throttled_max=8),
}
# runner-app.tf's throttled_vcpus at $50 a day: (50/24 - hosts x 0.016) / 0.027, rounded down, with imagine's 8 throttled
# hosts and dolphin's 14 (8 + 2 + 2 + 2).
GROUPS = {"imagine": dict(GROUP, throttled_vcpus=72), "dolphin": dict(GROUP, throttled_vcpus=68)}
# Dollars an hour per host at $0.027 per vCPU-hour plus $0.016 per host-hour.
RATE = {"s": 8 * 0.027 + 0.016, "l": 32 * 0.027 + 0.016, "xl": 64 * 0.027 + 0.016}
REFILL_H = 50 / 24


def load_budget_app(groups=None):
    app, ec2, ssm, secrets = load_app({f"github-runner/repo-pat/{r}": f"PAT-{r}" for r in BUDGET_REPOS})
    os.environ["REPOS"] = json.dumps(BUDGET_REPOS)
    os.environ["BUDGET_GROUPS"] = json.dumps(groups or GROUPS)
    return app, ec2


def launch_week_groups():
    # Starts at NOW, lasts exactly one week. The production dates are asserted against Terraform below.
    return dict(GROUPS, dolphin=dict(GROUPS["dolphin"], daily_usd=120, throttled_vcpus=176, launch_week={
        "start": NOW.isoformat(), "end": (NOW + timedelta(days=7)).isoformat(),
        "daily_usd": 192, "throttled_vcpus": 288,
    }))


def bucket(app, group, level, at=NOW, throttled=False, rate=0.0, spend=None, version=1):
    app.fake_dynamo.buckets[group] = {
        "group": {"S": group}, "level_usd": {"N": str(level)}, "updated_at": {"N": str(at.timestamp())},
        "rate_usd_h": {"N": str(rate)}, "throttled": {"BOOL": throttled},
        "spend": {"M": {h: {"N": str(v)} for h, v in (spend or {}).items()}}, "version": {"N": str(version)}}


def level_of(app, group):
    return float(app.fake_dynamo.buckets[group]["level_usd"]["N"])


def item(level, at, rate=0.0, throttled=False, spend=None, version=1):
    """A stored bucket as read_bucket() returns it."""
    return {"level_usd": level, "updated_at": at, "rate_usd_h": rate, "throttled": throttled, "spend": spend or {},
            "version": version}


def aged(repo, sizes, minutes, state="running", first=0):
    out = hosts(repo, sizes, first)
    for host in out:
        host["LaunchTime"], host["State"] = NOW - timedelta(minutes=minutes), {"Name": state}
    return out


class DolphinOrganizationPoolTests(unittest.TestCase):
    group_id = 123

    def load(self):
        app, ec2 = load_budget_app()
        patcher = mock.patch.dict(os.environ, {
            "DOLPHIN_POOL_GROUP_ID": str(self.group_id),
            "DOLPHIN_POOL_REPOS": json.dumps([DOLPHIN, FILMS]),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        return app, ec2

    def test_an_org_pool_delivery_holds_the_decision_lock_for_no_github_call(self):
        # #1401: the busiest path. deliver()'s own record of the job stands in for asking GitHub under the lock.
        app, ec2 = self.load()
        original, during = app.github, []

        def github(method, path, token, body=None):
            during.append((path, any(k[0] == "__decide__" for k in app.fake_dynamo.items)))
            if path.endswith("/generate-jitconfig"):
                return {"runner": {"name": body["name"]}, "encoded_jit_config": "JIT"}
            return original(method, path, token, body)

        job = {"repo": DOLPHIN, "action": "queued", "workflow_job": {"id": 7, "labels": ["self-hosted", "dolphin", "l"]}}
        with mock.patch.object(app, "github", side_effect=github), mock.patch.object(app, "org_pool_token", return_value="ORG"):
            self.assertEqual(app.handler(job, None)["outcome"], "launched")
        self.assertEqual([path for path, locked in during if locked], [], during)
        self.assertEqual([path for path, _ in during].count(f"/repos/{DOLPHIN}/actions/jobs/7"), 1, "asked once")

    def test_an_org_pool_job_its_record_shows_taken_launches_nothing(self):
        app, ec2 = self.load()
        app.github.job_details[7] = {"runner_name": "i-other"}
        job = {"repo": DOLPHIN, "action": "queued", "workflow_job": {"id": 7, "labels": ["self-hosted", "dolphin", "l"]}}
        with mock.patch.object(app, "org_pool_token", return_value="ORG"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app.handler(job, None)["outcome"], "not queued")
        self.assertEqual(ec2.launched, [])
        self.assertEqual(app.fake_dynamo.items, {}, "no claim, no lock left")

    def test_job_brokers_one_jit_credential_and_does_not_register_a_repo_runner(self):
        app, ec2 = self.load()
        original = app.github
        calls = []
        blob = "ABCD" * 1300

        def github(method, path, token, body=None):
            if path.endswith("/generate-jitconfig"):
                calls.append((method, path, token, body))
                self.assertEqual(len(ec2.launched), 1, "do not create a runner before EC2 accepted the host")
                return {"runner": {"name": body["name"]}, "encoded_jit_config": blob}
            return original(method, path, token, body)

        job = {"repo": DOLPHIN, "action": "queued", "workflow_job": {"id": 7, "labels": ["self-hosted", "dolphin", "l"]}}
        with mock.patch.object(app, "github", side_effect=github), mock.patch.object(app, "org_pool_token", return_value="ORG"):
            self.assertEqual(app.handler(job, None)["outcome"], "launched")
            self.assertEqual(app.handler(job, None)["outcome"], "exists")
        host = ec2.instances[0]["InstanceId"]
        self.assertEqual(calls, [("POST", "/orgs/dolphin-labs-hq/actions/runners/generate-jitconfig", "ORG", {
            "name": host, "runner_group_id": self.group_id,
            "labels": ["self-hosted", "Linux", "X64", "dolphin", "l"], "work_folder": "/home/runner/work",
        })])
        (put,) = app.ssm._fake.put
        self.assertEqual(put["Name"], f"/github-runner/bootstrap/{host}")
        self.assertEqual(put["Value"], blob)
        self.assertEqual(put["Tier"], "Advanced")
        script = launch_script(ec2.launched[0])
        self.assertNotIn(blob, script)
        self.assertIn("REGISTRATION='jit'", script)
        self.assertNotIn("registration-token", str(original.calls))
        self.assertEqual(app.tag(ec2.instances[0], "RunnerGroup"), str(self.group_id))

    def test_org_token_requires_exact_private_group_and_narrows_its_permissions(self):
        app, _ = self.load()
        cfg = app.config()[0][DOLPHIN]
        path = app.org_group_path(cfg)
        group = {"id": self.group_id, "name": "dolphin-linux", "visibility": "selected",
                 "allows_public_repositories": False, "default": False, "inherited": False,
                 "restricted_to_workflows": False}
        members = [{"full_name": r, "private": True} for r in [DOLPHIN, FILMS]]
        expiration = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        for extra, public in ((True, False), (False, True), (False, False)):
            with self.subTest(extra=extra, public=public), \
                    mock.patch.object(app, "app_credentials", return_value=(456, "JWT")), \
                    mock.patch.object(app, "github", side_effect=[
                        {"token": "ghs_test", "expires_at": expiration},
                        dict(group, allows_public_repositories=public),
                        {"total_count": 2 + extra, "repositories": members},
                    ]) as api:
                if extra or public:
                    with self.assertRaisesRegex(RuntimeError, "policy|allowlist"):
                        app.org_pool_token(cfg)
                else:
                    self.assertEqual(app.org_pool_token(cfg), "ghs_test")
                    self.assertEqual(api.call_args_list[-1].args, ("GET", f"{path}/repositories?per_page=100", "ghs_test"))
                api.assert_any_call("POST", "/app/installations/456/access_tokens", "JWT",
                                    body={"permissions": {"organization_self_hosted_runners": "write"}})

    def test_the_pool_backstop_is_the_doubled_burst_ceiling(self):
        # #1248: the backstop must not sit below the dolphin group's burst ceiling (runner-app.tf), or doubling that
        # ceiling changes nothing.
        app = self.load()[0]
        self.assertEqual((app.DOLPHIN_GROUP_MAX_HOSTS, app.DOLPHIN_GROUP_MAX_VCPUS), (32, 1024))
        tf = (ROOT / "runner-app.tf").read_text()
        self.assertIn("burst_max_vcpus = 1024", tf)

    def test_the_region_spot_quota_covers_every_app_pool_at_its_peak(self):
        # #1250: at 1,148 vCPUs us-west-1's spot quota, not the backstop, stopped the pool. It must hold the Dolphin pool's
        # backstop, imagine's and constellation's burst ceilings, colton-games at `max` hosts of its largest size and the
        # two metal dev boxes (96 vCPUs each), and Terraform may only raise it.
        app = self.load()[0]
        tf = (ROOT / "runner-app.tf").read_text()
        quota = int(re.search(r"app_runner_spot_quota_vcpus = (\d+)", tf).group(1))
        default_burst = int(re.search(r"burst_max_vcpus = (\d+) # vCPUs per repo in burst", tf).group(1))
        colton = int(re.search(r'"CoderColton/colton-games" += \{[^}]*max = (\d+)', tf).group(1))
        peak = app.DOLPHIN_GROUP_MAX_VCPUS + 2 * default_burst + colton * VCPUS["xl"] + 2 * 96
        self.assertGreaterEqual(quota, peak)
        self.assertIn('quota_code   = "L-34B43A08"', tf)
        self.assertIn("value        = max(local.app_runner_spot_quota_vcpus, data.aws_servicequotas_service_quota.app_runner_spot.value)", tf)
        alarm = tf.split('resource "aws_cloudwatch_metric_alarm" "app_runner_spot_quota"')[1].split("\n}\n")[0]
        self.assertIn('dimensions          = { Reason = "spot-quota" }', alarm)
        self.assertIn('metric_name         = "LaunchRefusals"', alarm)
        self.assertEqual(app.QUOTA_CODE, "MaxSpotInstanceCountExceeded")

    def test_spot_quota_use_is_alarmed_against_the_quota_as_granted(self):
        # #1259: AWS granted 1,600 of 3,072, and nothing said how full the quota was before launches were refused.
        tf = (ROOT / "runner-app.tf").read_text()
        alarm = tf.split('resource "aws_cloudwatch_metric_alarm" "app_runner_spot_usage"')[1].split("\n}\n")[0]
        self.assertIn('namespace   = "AWS/Usage"', alarm)
        self.assertIn('dimensions  = { Service = "EC2", Resource = "vCPU", Type = "Resource", Class = "Standard/Spot" }', alarm)
        self.assertIn('expression  = "usage / SERVICE_QUOTA(usage) * 100"', alarm)
        self.assertIn("threshold           = 80", alarm)
        # 03:15 on 2026-12-04: 1,120 in use of 1,148 is over the threshold; the same use of today's 1,600 is not.
        self.assertGreater(1120 / 1148 * 100, 80)
        self.assertLess(1120 / 1600 * 100, 80)

    def test_shared_burst_limits_include_cross_repo_hosts_and_unseen_claims(self):
        # At the pool's backstop by hosts (all s), and by vCPUs (all xl): DOLPHIN_GROUP_MAX_HOSTS and _MAX_VCPUS.
        hosts, vcpus = self.load()[0].DOLPHIN_GROUP_MAX_HOSTS, self.load()[0].DOLPHIN_GROUP_MAX_VCPUS
        for sizes, new_size in [(["s"] * hosts, "s"), (["xl"] * (vcpus // VCPUS["xl"]), "s")]:
            with self.subTest(sizes=sizes):
                app, ec2 = self.load()
                ec2.instances = aged(FILMS, sizes[:-1], 0)
                self.assertTrue(app.claim(FILMS, "not-visible", VCPUS[sizes[-1]]))
                cfg = app.config()[0][DOLPHIN]
                with mock.patch.object(app, "org_pool_token") as token:
                    self.assertEqual(app.ensure_runner(DOLPHIN, cfg, SUBNETS, "PAT", "1", new_size, [])[0], "cap")
                    token.assert_not_called()
                # #1250: each backstop refusal is counted under its own reason.
                self.assertEqual(app.REFUSALS, {"pool-hosts" if sizes[0] == "s" else "pool-vcpus": 1})

    def test_cross_repo_spot_attribution_and_cleanup_remain_inside_the_group(self):
        app, ec2 = self.load()
        host = instance("i-12345678", FILMS, "1", 0)
        ec2.instances = [host]
        self.assertIsNone(app.our_host(DOLPHIN, host["InstanceId"]), "legacy hosts belong to one repo")
        host["Tags"].append({"Key": "RunnerGroup", "Value": str(self.group_id)})
        self.assertEqual(app.our_host(DOLPHIN, host["InstanceId"]), host)
        self.assertIsNone(app.our_host(IMAGINE, host["InstanceId"]))
        cfg = app.config()[0][DOLPHIN]
        names = {"i-12345678": 17, "i-34567890": 18, "i-56789012": 19}
        runners = {n: {"id": i, "status": "offline", "labels": [{"name": "dolphin"}]} for n, i in names.items()}
        app.reap(DOLPHIN, cfg, "ORG", [], runners, pooled_dead={"i-34567890"})
        self.assertEqual(app.github.calls, [("DELETE", "/orgs/dolphin-labs-hq/actions/runners/18", "ORG")])

    def test_production_borrows_one_charged_host_at_both_throttled_caps(self):
        app, ec2 = self.load()
        bucket(app, "dolphin", 1.0, throttled=True)
        ec2.instances = aged(DOLPHIN, ["l"] * 8, 1, first=100)
        with mock.patch.dict(os.environ, {"DOLPHIN_PROD_GROUP_ID": "456"}):
            cfg = app.config()[0][DOLPHIN]
            original = app.github
            labels = ["self-hosted", "dolphin", "prod-l"]
            for job_id in (1, 2):
                original.job_details[job_id] = {"labels": labels, "run_id": 90, "name": app.PROD_JOB}
            run = {"event": "push", "head_branch": "main", "path": app.PROD_WORKFLOW,
                                     "head_repository": {"full_name": DOLPHIN}}
            jit = []
            def github(method, path, token, body=None):
                if path == f"/repos/{DOLPHIN}/actions/runs/90":
                    return run
                if path.endswith("/generate-jitconfig"):
                    jit.append(body)
                    return {"runner": {"name": body["name"]}, "encoded_jit_config": "a2V5"}
                return original(method, path, token, body)

            def launch(job, size):
                return app.ensure_runner(DOLPHIN, cfg, SUBNETS, "PAT", str(job), size, [])[0]

            with mock.patch.object(app, "github", side_effect=github), \
                    mock.patch.object(app, "org_pool_token", return_value="ORG"):
                self.assertEqual(launch(20, "l"), "cap")
                self.assertEqual(launch(1, app.PROD_SIZE), "launched")
                self.assertEqual(jit[0]["runner_group_id"], 456)
                self.assertIn("prod-l", jit[0]["labels"])
                self.assertNotIn("l", jit[0]["labels"])
                dedicated = ec2.instances.pop()
                self.assertEqual(app.host_rate(dedicated, cfg), RATE["l"])
                self.assertEqual(launch(2, app.PROD_SIZE), "production lane busy", "before EC2 sees the host")
                ec2.instances.append(dedicated)
                self.assertEqual(launch(2, app.PROD_SIZE), "production lane busy")
                self.assertEqual(launch(1, app.PROD_SIZE), "exists")
                self.assertEqual(launch(20, "l"), "cap")
                self.assertFalse(ec2.terminated)
                self.assertEqual(len(ec2.launched), 1)
                # Its claim outlives it (#1465), and holds the lane no longer than the host did.
                dedicated["State"]["Name"] = "terminated"
                self.assertIn((DOLPHIN, "1"), app.fake_dynamo.items)
                self.assertEqual(launch(2, app.PROD_SIZE), "launched")

    def test_production_job_must_be_the_deploy_from_the_main_workflow(self):
        app, _ = self.load()
        with mock.patch.dict(os.environ, {"DOLPHIN_PROD_GROUP_ID": "456"}):
            cfgs = app.config()[0]
            labels = ["self-hosted", "dolphin", app.PROD_SIZE]
            self.assertIsNone(app.job_size(cfgs[FILMS], labels))
            job = {"name": app.PROD_JOB, "run_id": 99, "labels": labels}
            run = {"event": "workflow_dispatch", "head_branch": "main", "path": app.PROD_WORKFLOW,
                   "head_repository": {"full_name": DOLPHIN}}
            # A release after main's CI (workflow_run) is the deploy from main too.
            with mock.patch.object(app, "github", return_value=dict(run, event="workflow_run")):
                self.assertTrue(app.production_job(DOLPHIN, cfgs[DOLPHIN], job, "PAT"))
            # So is the release kick ci.yml sends once main's Linux gates pass (repository_dispatch, main-ci-gates).
            with mock.patch.object(app, "github", return_value=dict(run, event="repository_dispatch")):
                self.assertTrue(app.production_job(DOLPHIN, cfgs[DOLPHIN], job, "PAT"))
            for change in ({}, {"event": "pull_request_target"}, {"path": ".github/workflows/ci.yml"},
                           {"head_branch": "feature"}, {"head_repository": {"full_name": FILMS}}):
                with self.subTest(change=change), mock.patch.object(app, "github", return_value=dict(run, **change)):
                    self.assertEqual(app.production_job(DOLPHIN, cfgs[DOLPHIN], job, "PAT"), not change)
            with mock.patch.object(app, "github", side_effect=AssertionError):
                for change in ({"name": "stage"}, {"labels": ["self-hosted", "dolphin", "l"]}):
                    self.assertFalse(app.production_job(DOLPHIN, cfgs[DOLPHIN], dict(job, **change), "PAT"))

    def test_missed_delivery_behind_ci_is_found_from_the_workflow_and_offered_first(self):
        app, _ = self.load()
        with mock.patch.dict(os.environ, {"DOLPHIN_PROD_GROUP_ID": "456"}):
            cfg = app.config()[0][DOLPHIN]
            api = app.github
            api.runs[DOLPHIN, "queued"] = [1]
            api.jobs[1] = [{"id": 1, "status": "queued", "labels": ["dolphin", "lq"]}]
            api.jobs[98] = [{"id": 500, "status": "queued", "name": app.PROD_JOB, "labels": ["dolphin", "prod-l"]}]
            def github(method, path, token, body=None):
                if path.startswith(f"/repos/{DOLPHIN}/actions/workflows/cloudflare-stage.yml/runs?"):
                    return {"workflow_runs": [{"id": 98}]}
                return api(method, path, token, body)
            with mock.patch.object(app, "github", side_effect=github):
                self.assertEqual(app.queued_jobs(DOLPHIN, cfg, "PAT"), [("500", "prod-l"), ("1", "lq")])

    def test_production_group_rejects_ordinary_groups_and_other_workflow_refs(self):
        app, _ = self.load()
        with mock.patch.dict(os.environ, {"DOLPHIN_PROD_GROUP_ID": "456"}):
            cfg = app.production_group(app.config()[0][DOLPHIN])
            expected = {"id": 456, "name": "dolphin-production", "visibility": "selected", "inherited": False,
                        "allows_public_repositories": False, "default": False, "restricted_to_workflows": True,
                        "selected_workflows": [app.PROD_WORKFLOW_REF]}
            tokens = {"token": "ghs_test", "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
            members = {"total_count": 1, "repositories": [{"full_name": DOLPHIN, "private": True}]}
            for change in ({"restricted_to_workflows": False}, {"selected_workflows": []},
                           {"selected_workflows": [app.PROD_WORKFLOW_REF.replace("main", "feature")]}, {}):
                with self.subTest(change=change), mock.patch.object(app, "app_credentials", return_value=(1, "JWT")), \
                        mock.patch.object(app, "github", side_effect=[tokens, dict(expected, **change), members]):
                    if change:
                        with self.assertRaisesRegex(RuntimeError, "policy"):
                            app.org_pool_token(cfg)
                    else:
                        self.assertEqual(app.org_pool_token(cfg), "ghs_test")

    def test_a_full_burst_leaves_one_host_and_its_vcpus_for_production(self):
        app, ec2 = self.load()
        with mock.patch.dict(os.environ, {"DOLPHIN_PROD_GROUP_ID": "456"}):
            cfg = app.config()[0][DOLPHIN]
            # One host and one l's vCPUs short of the backstop: the place kept for production.
            room = app.DOLPHIN_GROUP_MAX_VCPUS - 2 * VCPUS["l"]
            self.assertEqual(room % VCPUS["xl"], 0)
            for existing, request in ((["s"] * (app.DOLPHIN_GROUP_MAX_HOSTS - 1), "s"),
                                      (["xl"] * (room // VCPUS["xl"]) + ["l"], "xl")):
                ec2.instances = aged(FILMS, existing, 0, first=100)
                with self.subTest(existing=len(existing)), mock.patch.object(app, "org_pool_token") as token:
                    self.assertEqual(app.ensure_runner(DOLPHIN, cfg, SUBNETS, "PAT", "8", request, [])[0], "cap")
                    token.assert_not_called()

    def test_reconcile_reaps_the_production_host_from_its_own_group(self):
        app, ec2 = self.load()
        name = "i-12345678"
        host = instance(name, DOLPHIN, "7", 20, app.PROD_SIZE)
        host["Tags"].append({"Key": "RunnerGroup", "Value": "456"})
        ec2.instances.append(host)
        api = app.github
        def github(method, path, token, body=None):
            if "/runner-groups/" in path:
                records = [{"id": 19, "name": name, "busy": True, "status": "online"}] if "/456/" in path else []
                return {"runners": records}
            return api(method, path, token, body)
        with mock.patch.dict(os.environ, {"DOLPHIN_PROD_GROUP_ID": "456"}), \
                mock.patch.object(app, "github", side_effect=github), mock.patch.object(app, "org_pool_token", return_value="ORG"):
            result = app.reconcile(DOLPHIN, app.config()[0][DOLPHIN], SUBNETS)
            self.assertEqual(result["live"], 1)
            self.assertEqual(result["vcpus"], 32)
            self.assertFalse(ec2.terminated)

    def test_the_pooled_reconcile_lists_the_organizations_mac_runners_with_its_token(self):
        # #1270: the Mac pool's runner state comes from the organization listing, read with the pool's own token.
        app, ec2 = self.load()
        app.MAC.update(queued={}, scanned=False, runners=None)
        api = app.github
        def github(method, path, token, body=None):
            if path.startswith(app.ORG_RUNNERS_PATH + "?"):
                return {"runners": [{"name": "mini-4", "status": "online", "busy": True,
                                     "labels": [{"name": "self-hosted"}, {"name": "macOS"}, {"name": "ios-pool"}]}]}
            if "/runner-groups/" in path:
                return {"runners": []}
            return api(method, path, token, body)
        with mock.patch.object(app, "github", side_effect=github), mock.patch.object(app, "org_pool_token", return_value="ORG"), \
                contextlib.redirect_stdout(io.StringIO()):
            app.reconcile(DOLPHIN, app.config()[0][DOLPHIN], SUBNETS)
        self.assertEqual(app.MAC["runners"], [("mini-4", True, True)])

    def test_no_org_grant_keeps_ec2_unchanged_and_releases_launch_claim(self):
        app, ec2 = self.load()
        cfg = app.config()[0][DOLPHIN]
        with mock.patch.object(app, "org_pool_token", side_effect=RuntimeError("no org grant")):
            with self.assertRaisesRegex(RuntimeError, "no org grant"):
                app.ensure_runner(DOLPHIN, cfg, SUBNETS, "PAT", "7", "l", [])
        self.assertEqual(ec2.launched, [])
        self.assertEqual(app.active_claims(DOLPHIN), {})

    def test_a_busy_runner_covers_its_sponsor_until_a_sibling_assignment_is_confirmed(self):
        app, ec2 = self.load()
        name = "i-12345678"
        host = instance(name, DOLPHIN, "7", 2, "s")
        host["Tags"].append({"Key": "RunnerGroup", "Value": str(self.group_id)})
        ec2.instances.append(host)
        cfg = app.config()[0][DOLPHIN]
        original = app.github
        original.runs[DOLPHIN, "queued"] = [24]
        original.jobs[24] = [{"id": 7, "status": "queued", "labels": ["self-hosted", "dolphin", "s"]}]

        def github(method, path, token, body=None):
            if path.startswith(f"{app.org_group_path(cfg)}/runners?"):
                return {"runners": [{"name": name, "status": "online", "busy": True}]}
            if path.endswith("/generate-jitconfig"):
                return {"runner": {"name": body["name"]}, "encoded_jit_config": "a2V5"}
            return original(method, path, token, body)

        with mock.patch.object(app, "github", side_effect=github), mock.patch.object(app, "org_pool_token", return_value="ORG"):
            result = app.reconcile(DOLPHIN, cfg, SUBNETS)
            self.assertEqual(result["outcomes"], {"exists": 1})
            self.assertEqual(ec2.launched, [])
            original.runs[FILMS, "in_progress"] = [25]
            original.jobs[25] = [{"id": 8, "status": "in_progress", "runner_name": name}]
            result = app.reconcile(DOLPHIN, cfg, SUBNETS)
            self.assertEqual(result["outcomes"], {"launched": 1})
            self.assertEqual(len(ec2.launched), 1)
            self.assertEqual(app.tag(ec2.instances[-1], "JobId"), "7")

    def test_rollback_does_not_reap_an_active_pool_runner_missing_from_the_repo_listing(self):
        app, ec2 = load_budget_app()
        host = instance("i-12345678", DOLPHIN, "7", 30)
        host["Tags"].append({"Key": "RunnerGroup", "Value": str(self.group_id)})
        ec2.instances = [host]
        result = app.reconcile(DOLPHIN, BUDGET_REPOS[DOLPHIN], SUBNETS)
        self.assertEqual(host["State"]["Name"], "running")
        self.assertEqual(result["live"], 1)


class BudgetArithmeticTests(unittest.TestCase):
    """bucket_step(): refill at $50/86,400 s, drain by what the hosts cost, capped at two days' budget."""

    def step(self, app, stored, listed, now=NOW, g=GROUP):
        return app.bucket_step(stored, now.timestamp(), listed, lambda i: BUDGET_REPOS[IMAGINE], g)

    def test_launch_week_uses_only_the_seconds_in_the_window_on_a_warm_controller(self):
        app, _ = load_budget_app(launch_week_groups())
        end = NOW + timedelta(days=7)
        for boundary, expected_before, expected_after in ((NOW, 176, 288), (end, 288, 176)):
            with self.subTest(boundary=boundary):
                before = boundary - timedelta(minutes=30)
                app.now = lambda: before
                bucket(app, "dolphin", 37, at=before, throttled=True)
                app.update_bucket("dolphin", BUDGET_REPOS, [])
                self.assertEqual(app.budget_groups()["dolphin"]["throttled_vcpus"], expected_before)
                app.now = lambda: boundary
                self.assertEqual(app.budget_groups()["dolphin"]["throttled_vcpus"], expected_after)
                app.now = lambda: boundary + timedelta(minutes=30)
                state = app.update_bucket("dolphin", BUDGET_REPOS, [])
                self.assertEqual(state["level_usd"], 37 + 5 / 2 + 8 / 2)
                self.assertEqual(state["capacity"], 384 if boundary == NOW else 240)
                self.assertEqual(state["daily_usd"], 192 if boundary == NOW else 120)

    def test_launch_week_deploy_preserves_existing_balance_and_spend_without_retroactive_credit(self):
        app, _ = load_budget_app(launch_week_groups())
        app.now = lambda: NOW + timedelta(hours=2)
        hour = str(int(NOW.timestamp()))
        bucket(app, "dolphin", 37, at=NOW, throttled=True, rate=2, spend={hour: 9})
        changed = app.update_bucket("dolphin", BUDGET_REPOS, [])
        self.assertEqual((changed["level_usd"], changed["spend_7d"], changed["throttled"]), (43, 13, True))
        app.now = lambda: NOW + timedelta(hours=3)
        self.assertEqual(app.update_bucket("dolphin", BUDGET_REPOS, [])["level_usd"], 51)
        # A fresh controller also reads the marker on the item, so changing process cannot restart the launch window.
        fresh, _ = load_budget_app(launch_week_groups())
        fresh.fake_dynamo.buckets = app.fake_dynamo.buckets
        fresh.now = lambda: NOW + timedelta(hours=4)
        self.assertEqual(fresh.update_bucket("dolphin", BUDGET_REPOS, [])["level_usd"], 59)

    def test_expiry_clamps_the_bank_before_draining_after_the_boundary_and_counts_each_host_once(self):
        app, _ = load_budget_app(launch_week_groups())
        end = NOW + timedelta(days=7)
        before = end - timedelta(hours=1)
        app.now = lambda: before
        policy = app.budget_policies()["dolphin"]
        stored = item(380, before.timestamp(), rate=10, spend={"1": 7})
        stored["window_start"] = policy["launch_week"]["start"]
        # Ten dollars per hour of previously running hosts; an L joins halfway through the final hour.
        host = dict(aged(DOLPHIN, ["l"], 1)[0], LaunchTime=end - timedelta(minutes=30))
        exact = self.step(app, stored, [host], end, policy)
        self.assertEqual(exact["level_usd"], 240)
        later = self.step(app, stored, [host], end + timedelta(hours=1), policy)
        self.assertAlmostEqual(later["drained"], 20 + 1.5 * RATE["l"])
        self.assertAlmostEqual(later["level_usd"], 240 + 5 - 10 - RATE["l"])

    def test_an_hour_refills_a_twenty_fourth_of_the_budget_and_drains_what_ran(self):
        app, _ = load_budget_app()
        t = NOW.timestamp()
        # An l host live across the whole hour: charged the hour.
        state = self.step(app, item(40, t - 3600, rate=RATE["l"]), aged(IMAGINE, ["l"], 120))
        self.assertAlmostEqual(state["drained"], RATE["l"], places=9)
        self.assertAlmostEqual(state["level_usd"], 40 + REFILL_H - RATE["l"], places=9)
        # One launched half-way through: charged from its launch.
        state = self.step(app, item(40, t - 3600), aged(IMAGINE, ["l"], 30))
        self.assertAlmostEqual(state["drained"], RATE["l"] / 2, places=9)
        # One live at the last update and gone now: charged the whole interval, through the rate stored then.
        state = self.step(app, item(40, t - 3600, rate=RATE["l"]), [])
        self.assertAlmostEqual(state["drained"], RATE["l"], places=9)
        # One launched since the last update and terminated already (EC2 still lists it): charged from launch to now.
        state = self.step(app, item(40, t - 3600), aged(IMAGINE, ["l"], 20, state="terminated"))
        self.assertAlmostEqual(state["drained"], RATE["l"] * 20 / 60, places=9)
        self.assertAlmostEqual(state["rate_usd_h"], 0.0, places=9, msg="a terminated host burns nothing from now on")

    def test_a_host_costs_its_own_regions_price_and_the_dearest_regions_where_none_is_known(self):
        with mock.patch.dict(os.environ, {"REGION_COST": '{"us-east-2": [0.022, 0.014]}'}):
            app, _ = load_budget_app()
        start = NOW - timedelta(hours=1)
        stored = {"level_usd": 50.0, "updated_at": start.timestamp(), "rate_usd_h": 0.0, "throttled": False, "spend": {}, "version": 1}
        ohio, west = 32 * 0.022 + 0.014, RATE["l"]
        for place, rate in (({"AvailabilityZone": "us-east-2a"}, ohio), ({"AvailabilityZone": "us-east-2c"}, ohio),
                            ({"AvailabilityZone": "us-west-1c"}, west), ({}, west), (None, west)):
            with self.subTest(place=place):
                host = dict(aged(IMAGINE, ["l"], 60)[0], **({} if place is None else {"Placement": place}))
                state = self.step(app, stored, [host])
                self.assertAlmostEqual(state["drained"], rate, places=6)
                self.assertAlmostEqual(state["level_usd"], 50 + REFILL_H - rate, places=6)
                self.assertAlmostEqual(state["rate_usd_h"], rate, places=6)
        # A launch not listed yet has no region: the mode decision counts it at the dearest price.
        self.assertAlmostEqual(app.size_rate(BUDGET_REPOS[IMAGINE], "l"), west, places=6)

    def test_the_level_is_kept_when_a_regions_price_changes(self):
        # Applying a new price leaves the stored item alone. The interval in flight was opened at the old rate and is
        # charged at it; the next one is charged at the new.
        with mock.patch.dict(os.environ, {"REGION_COST": '{"us-east-2": [0.022, 0.014]}'}):
            app, _ = load_budget_app()
        stored = {"level_usd": 40.0, "updated_at": (NOW - timedelta(minutes=2)).timestamp(), "rate_usd_h": RATE["l"],
                  "throttled": True, "spend": {}, "version": 1}
        host = dict(aged(IMAGINE, ["l"], 60)[0], Placement={"AvailabilityZone": "us-east-2a"})
        first = self.step(app, stored, [host])
        self.assertAlmostEqual(first["level_usd"], 40 + (REFILL_H - RATE["l"]) / 30, places=6)
        second = self.step(app, first, [host], NOW + timedelta(minutes=2))
        self.assertAlmostEqual(second["level_usd"], first["level_usd"] + (REFILL_H - 32 * 0.022 - 0.014) / 30, places=6)

    def test_the_level_is_capped_at_two_days_budget_and_never_goes_below_zero(self):
        app, _ = load_budget_app()
        t = NOW.timestamp()
        self.assertEqual(self.step(app, item(99, t - 3600), [])["level_usd"], 100, "capacity is 2 x $50")
        self.assertEqual(self.step(app, item(1, t - 3600, rate=8 * RATE["xl"]), aged(IMAGINE, ["xl"] * 8, 90))["level_usd"], 0)
        one_day = dict(GROUP, capacity_days=1)
        self.assertEqual(self.step(app, item(49, t - 3600), [], g=one_day)["level_usd"], 50)

    def test_time_moving_backwards_counts_as_none_and_a_huge_gap_as_three_hours(self):
        app, _ = load_budget_app()
        t = NOW.timestamp()
        state = self.step(app, item(40, t + 600, rate=RATE["s"]), aged(IMAGINE, ["s"], 30))
        self.assertEqual((state["level_usd"], state["drained"], state["elapsed"], state["updated_at"]), (40, 0.0, 0.0, t))
        state = self.step(app, item(0, t - 10 * 86400), [])
        self.assertEqual(state["elapsed"], 3 * 3600, "a gap is clamped to MAX_LIFETIME")
        self.assertAlmostEqual(state["level_usd"], 50 * 3 / 24, places=9)

    def test_the_7_day_spend_keeps_168_hours_of_drain(self):
        app, _ = load_budget_app()
        t = NOW.timestamp()
        old, recent = str(int(t - 8 * 86400) // 3600 * 3600), str(int(t - 6 * 86400) // 3600 * 3600)
        state = self.step(app, item(40, t - 3600, rate=RATE["l"], spend={old: 30.0, recent: 12.5}), aged(IMAGINE, ["l"], 120))
        self.assertNotIn(old, state["spend"])
        self.assertAlmostEqual(sum(state["spend"].values()), 12.5 + RATE["l"], places=9)

    def test_a_group_idle_two_days_bursts_on_day_three_past_a_one_day_bucket_and_stops_at_two_days(self):
        app, _ = load_budget_app()

        def run(g):
            t, stored = NOW.timestamp(), item(0, NOW.timestamp())
            for _ in range(3 * 720):                                    # three idle days of 2-minute reconciles
                t += 120
                stored = self.step(app, stored, [], now=datetime.fromtimestamp(t, timezone.utc), g=g)
                self.assertLessEqual(stored["level_usd"], 50 * g["capacity_days"] + 1e-9)
            banked, start = stored["level_usd"], t
            burst = [dict(h, LaunchTime=datetime.fromtimestamp(t, timezone.utc)) for h in aged(IMAGINE, ["s"] * 64, 0)]
            spent = 0.0
            while not stored["throttled"]:                              # 64 s hosts, 512 vCPUs, until it throttles
                t += 120
                stored = self.step(app, stored, burst, now=datetime.fromtimestamp(t, timezone.utc), g=g)
                spent += stored["drained"]
            return banked, spent, (t - start) / 3600

        banked, spent, hours = run(GROUP)
        self.assertAlmostEqual(banked, 100, places=6, msg="three idle days bank two days' budget, not three")
        one_day_banked, one_day_spent, _ = run(dict(GROUP, capacity_days=1))
        self.assertAlmostEqual(one_day_banked, 50, places=6)
        self.assertGreater(spent, 50 + REFILL_H * hours, "more than a one-day bucket could ever let out in that time")
        self.assertGreater(spent, 2.5 * one_day_spent)
        self.assertLessEqual(spent, 100 + REFILL_H * hours + 1e-6, "no more than the two-day bank plus the refill")

    def test_the_mode_throttles_at_the_reserve_or_the_projection_and_resumes_only_at_the_higher_mark(self):
        app, _ = load_budget_app()
        throttle = app.would_throttle
        self.assertTrue(throttle(14.99, False, 0, GROUP), "under the 15% reserve")
        self.assertFalse(throttle(15.0, False, 0, GROUP))
        burn = 9 * RATE["xl"]                                           # $15.70/h: empties $25 within two hours
        self.assertTrue(throttle(25.0, False, burn, GROUP))
        self.assertFalse(throttle(30.0, False, burn, GROUP))
        self.assertTrue(throttle(29.99, True, 0, GROUP), "throttled stays throttled below the 30% mark")
        self.assertFalse(throttle(30.0, True, 0, GROUP))
        self.assertTrue(throttle(80.0, True, 50.0, GROUP), "and resumes only with a clear projection")


class BudgetLaunchTests(unittest.TestCase):
    """The bucket deciding launches through ensure_runner() and the reconcile."""

    def ensure(self, app, repo, job, size, live=None):
        app.LISTINGS.clear()   # as an invocation of its own
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            outcome, _ = app.ensure_runner(repo, BUDGET_REPOS[repo], SUBNETS, "PAT", str(job), size, list(live or []))
        return outcome, out.getvalue()

    def reconcile(self, app):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = app.handler({"reconcile": True}, None)
        return result, out.getvalue()

    def test_launch_capacity_returns_to_176_on_expiry_without_restarting_or_terminating(self):
        app, ec2 = load_budget_app(launch_week_groups())
        end = NOW + timedelta(days=7)
        app.now = lambda: end - timedelta(seconds=1)
        ec2.instances += aged(FILMS, ["l"] * 5, 1)
        bucket(app, "dolphin", 37, at=app.now(), throttled=True)
        self.assertEqual(self.ensure(app, DOLPHIN, 100, "l")[0], "launched")  # 160 + 32 fits within 288
        app.now = lambda: end
        outcome, message = self.ensure(app, DOLPHIN, 101, "l")
        self.assertEqual(outcome, "cap")
        self.assertIn("176 vCPUs", message)
        self.assertIn("of $240.00", message)
        self.assertEqual(ec2.terminated, [])

    def test_a_host_launched_while_ec2_was_answering_is_charged_once(self):
        # The listing began at 10 s before NOW and shows a host launched 8 s before: the bucket moves to the listing's
        # start, and the next step charges the host from its launch, not also as one that has gone.
        app, ec2 = load_budget_app()
        bucket(app, "imagine", 50.0, at=NOW - timedelta(seconds=60), version=4)
        repos, start = app.config()[0], NOW.timestamp() - 10
        host = aged(IMAGINE, ["xl"], 1)[0]
        host["LaunchTime"] = NOW - timedelta(seconds=8)
        state = app.update_bucket("imagine", repos, [host], at=start)
        self.assertGreater(state["burn_h"], 0, "the mode counts it")
        rate, before = app.host_rate(host, repos[IMAGINE]), level_of(app, "imagine")
        app.update_bucket("imagine", repos, [host], at=start + 120)
        self.assertAlmostEqual(level_of(app, "imagine"), before + REFILL_H * 120 / 3600 - rate * 118 / 3600, places=5)

    def test_a_listing_from_before_the_buckets_last_step_does_not_move_it_back(self):
        # Another decision stepped the bucket after this one listed the fleet: charging from this listing would refill and
        # drain the same seconds twice. Only a change of mode is stored.
        app, ec2 = load_budget_app()
        bucket(app, "imagine", 50.0, at=NOW, version=4)
        app.fake_dynamo.buckets["imagine"]["rate_usd_h"] = {"N": "2.5"}
        repos, held = app.config()[0], dict(app.fake_dynamo.buckets["imagine"])
        earlier = NOW.timestamp() - 10
        state = app.update_bucket("imagine", repos, [], 1.0, at=earlier)
        self.assertEqual((state["level_usd"], state["throttled"]), (50.0, False))
        self.assertEqual(app.fake_dynamo.buckets["imagine"], held)
        state = app.update_bucket("imagine", repos, [], 1000.0, at=earlier)
        self.assertTrue(state["throttled"])
        after = app.fake_dynamo.buckets["imagine"]
        self.assertTrue(after["throttled"]["BOOL"])
        self.assertEqual([float(after[k]["N"]) for k in ("level_usd", "updated_at")], [50.0, NOW.timestamp()])
        self.assertEqual(float(after["rate_usd_h"]["N"]), 2.5, "the rate of the newer listing")

    def test_launches_ec2_does_not_list_yet_count_in_the_mode_decision(self):
        # Five xl launches EC2 has not listed yet: the sixth decision counts their claims as burn ($10.46/h with its own),
        # which empties the $16 bucket within the 2-hour lookahead, so it throttles; counting only listed hosts, every
        # decision would see an empty group and keep bursting.
        app, ec2 = load_budget_app()
        ec2.listing_lags = True
        bucket(app, "imagine", 16.0)
        outcomes = [self.ensure(app, IMAGINE, job, "xl")[0] for job in range(1, 7)]
        self.assertEqual(outcomes, ["launched"] * 5 + ["cap"])
        self.assertTrue(app.fake_dynamo.buckets["imagine"]["throttled"]["BOOL"])

    def test_a_claim_whose_host_already_ended_is_not_held_against_the_group(self):
        # dolphin-films' host is listed, terminated, while its claim waits for films' next round: dolphin-labs must not
        # count that claim as vCPUs in use.
        app, ec2 = load_budget_app()
        ec2.listing_lags = True
        bucket(app, "dolphin", 5.0, throttled=True)
        self.assertEqual(self.ensure(app, FILMS, 1, "l")[0], "launched")
        kw = ec2.launched[-1]
        ec2.instances.append({"InstanceId": "i-ended", "Tags": kw["TagSpecifications"][0]["Tags"], "LaunchTime": NOW,
                              "State": {"Name": "terminated"}, "ClientToken": kw["ClientToken"]})
        ec2.listing_lags = False
        self.assertEqual(self.ensure(app, DOLPHIN, 2, "xl")[0], "launched", "the group holds nothing")

    def test_burst_under_budget_lets_imagine_past_its_old_cap_of_8(self):
        app, ec2 = load_budget_app()
        ec2.instances += aged(IMAGINE, ["s"] * 8, 5)
        outcome, _ = self.ensure(app, IMAGINE, 9, "s")
        self.assertEqual(outcome, "launched", "a full bucket bursts past the throttled cap of 8")
        self.assertEqual(len(ec2.launched), 1)
        stored = app.fake_dynamo.buckets["imagine"]
        self.assertEqual((stored["throttled"], level_of(app, "imagine")), ({"BOOL": False}, 100.0))
        self.assertEqual(app.limits(BUDGET_REPOS[IMAGINE], False), (64, 512))
        self.assertEqual(app.limits(BUDGET_REPOS[IMAGINE], True), (8, None), "throttled vCPUs are the group's (72)")
        self.assertEqual(app.limits(dict(BUDGET_REPOS[IMAGINE], max=0), False), (0, 512), "max = 0 still stops it")

    def test_a_projection_that_would_empty_within_the_lookahead_throttles_and_refuses_the_9th_host(self):
        app, ec2 = load_budget_app()
        live = aged(IMAGINE, ["xl"] * 8, 5)
        ec2.instances += live
        bucket(app, "imagine", 25.0, rate=8 * RATE["xl"])
        self.assertFalse(app.would_throttle(25.0, False, 8 * RATE["xl"], GROUP), "without the 9th the projection is clear")
        outcome, log = self.ensure(app, IMAGINE, 9, "xl")
        self.assertEqual(outcome, "cap")
        self.assertIn("ejc3/imagine: at its cap of 8 runners; job 9 waits (throttled, budget imagine at $25.00 of $100.00)", log)
        self.assertEqual(ec2.launched, [])
        self.assertEqual(app.fake_dynamo.buckets["imagine"]["throttled"], {"BOOL": True})
        self.assertEqual(app.fake_dynamo.items, {}, "a job held back by the bucket takes no claim")

    def test_a_throttled_group_stays_throttled_until_the_level_clears_the_resume_mark(self):
        app, ec2 = load_budget_app()
        ec2.instances += aged(IMAGINE, ["s"] * 8, 5)
        bucket(app, "imagine", 28.0, throttled=True, rate=8 * RATE["s"])
        self.assertFalse(app.would_throttle(28.0, False, 9 * RATE["s"], GROUP), "in burst, $28 would let the 9th through")
        outcome, log = self.ensure(app, IMAGINE, 9, "s")
        self.assertEqual(outcome, "cap")
        self.assertIn("(throttled, budget imagine at $28.00 of $100.00)", log)
        bucket(app, "imagine", 31.0, throttled=True, rate=8 * RATE["s"], version=7)
        self.assertEqual(self.ensure(app, IMAGINE, 9, "s")[0], "launched")
        self.assertEqual(app.fake_dynamo.buckets["imagine"]["throttled"], {"BOOL": False})

    def test_a_missing_bucket_starts_full(self):
        app, ec2 = load_budget_app()
        self.reconcile(app)
        self.assertEqual({g: level_of(app, g) for g in app.fake_dynamo.buckets}, {"imagine": 100.0, "dolphin": 100.0})
        bucket(app, "imagine", 3.0, at=NOW - timedelta(minutes=2))
        del app.fake_dynamo.buckets["imagine"]                          # deleted by hand
        self.reconcile(app)
        self.assertEqual(level_of(app, "imagine"), 100.0)

    def test_a_lost_write_rereads_and_counts_the_interval_once(self):
        app, ec2 = load_budget_app()
        bucket(app, "imagine", 50.0, at=NOW - timedelta(hours=1), version=4)
        # Another writer refilled the same hour first; the loser must start from its state, not refill the hour again.
        app.fake_dynamo.conflicts = 1
        app.fake_dynamo.rival = lambda held: dict(held, level_usd={"N": str(50 + REFILL_H)},
                                                  updated_at={"N": str(NOW.timestamp())}, version={"N": "5"})
        self.assertEqual(self.ensure(app, IMAGINE, 1, "s")[0], "launched")
        self.assertAlmostEqual(level_of(app, "imagine"), 50 + REFILL_H, places=5)
        self.assertEqual(len(app.fake_dynamo.bucket_writes), 2)
        self.assertEqual(app.fake_dynamo.buckets["imagine"]["version"], {"N": "6"})

    def test_a_bucket_that_keeps_changing_defers_the_launch(self):
        app, ec2 = load_budget_app()
        bucket(app, "imagine", 50.0, at=NOW - timedelta(minutes=2), version=4)
        app.fake_dynamo.conflicts = 3
        app.fake_dynamo.rival = lambda held: held and dict(held, version={"N": str(int(held["version"]["N"]) + 1)})
        outcome, log = self.ensure(app, IMAGINE, 1, "s")
        self.assertEqual(outcome, "deferred")
        self.assertIn("budget imagine: the bucket changed under 3 writes in a row; job 1 waits for the next round", log)
        self.assertEqual((ec2.launched, app.fake_dynamo.items), ([], {}), "no launch and no claim")
        # In a reconcile the backlog stops there, as at a cap.
        app.github.runs[(IMAGINE, "queued")] = [1]
        app.github.jobs[1] = [{"id": n, "status": "queued", "labels": ["self-hosted", "imagine", "s"]} for n in (21, 22)]
        # Every write loses: the round's own updates (dolphin's, then imagine's, three each, skipped and logged) and
        # the first job's three.
        app.fake_dynamo.conflicts = 9
        result, _ = self.reconcile(app)
        self.assertEqual([r["outcomes"] for r in result if r["repo"] == IMAGINE], [{"deferred": 1}])

    def test_the_dolphin_repos_share_one_bucket(self):
        app, ec2 = load_budget_app()
        ec2.instances += aged(DOLPHIN, ["s"] * 3, 120) + aged(FILMS, ["l"] * 2, 120, first=10)
        bucket(app, "dolphin", 60.0, at=NOW - timedelta(hours=1), rate=3 * RATE["s"] + 2 * RATE["l"])
        self.reconcile(app)
        self.assertEqual(sorted(app.fake_dynamo.buckets), ["dolphin", "imagine"], "one bucket for every dolphin repo")
        self.assertAlmostEqual(level_of(app, "dolphin"), 60 + REFILL_H - 3 * RATE["s"] - 2 * RATE["l"], places=5)
        # dolphin-labs' burn throttles dolphin-films: films has two small hosts, and its xl job meets its throttled cap.
        app, ec2 = load_budget_app()
        ec2.instances += aged(DOLPHIN, ["xl"] * 8, 5) + aged(FILMS, ["s"] * 2, 5, first=10)
        bucket(app, "dolphin", 25.0, rate=8 * RATE["xl"] + 2 * RATE["s"])
        outcome, log = self.ensure(app, FILMS, 9, "xl")
        self.assertEqual(outcome, "cap")
        self.assertIn("at its cap of 2 runners; job 9 waits (throttled, budget dolphin at $25.00 of $100.00)", log)

    def test_throttled_spend_cannot_outrun_the_refill(self):
        # Throttled, the group fills to its 72 vCPUs whatever the sizes, and what it then burns is under the refill, so
        # the bucket cannot drain while throttled.
        for sizes in (["s"] * 12, ["l"] * 4, ["xl", "s", "s", "l"], ["l", "s"] * 6):
            app, ec2 = load_budget_app()
            bucket(app, "imagine", 5.0, throttled=True)
            for job, size in enumerate(sizes):
                self.ensure(app, IMAGINE, job, size)
            live = [{t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]} for kw in ec2.launched]
            vcpus = sum(int(t["Vcpus"]) for t in live)
            burn = sum(RATE[t["Size"]] for t in live)
            self.assertLessEqual(vcpus, 72, sizes)
            self.assertLessEqual(burn, REFILL_H, (sizes, burn))
            self.assertLessEqual(len(live), 8, sizes)
            # The bucket then rises an hour later, never falls.
            app.now = lambda: NOW + timedelta(hours=1)
            state = app.update_bucket("imagine", BUDGET_REPOS, [dict(h, State={"Name": "running"}) for h in ec2.instances])
            self.assertGreaterEqual(state["level_usd"], 5.0, sizes)
        # The cap the reconcile holds the group to, from Terraform's formula at these constants.
        self.assertEqual(math.floor((50 / 24 - 8 * 0.016) / 0.027), 72)
        self.assertEqual(math.floor((50 / 24 - 14 * 0.016) / 0.027), 68)
        self.assertEqual(math.floor((120 / 24 - 14 * 0.016) / 0.027), 176)
        self.assertEqual(math.floor((192 / 24 - 14 * 0.016) / 0.027), 288, "dolphin at $192 a day (runner-app.tf)")

    def test_a_single_large_job_runs_when_its_throttled_group_holds_nothing(self):
        # A $20 a day group's throttled cap is under one xl host's 64 vCPUs; the xl still runs, alone.
        small = dict(GROUP, daily_usd=20, throttled_vcpus=26)
        app, ec2 = load_budget_app({"imagine": small, "dolphin": small})
        bucket(app, "imagine", 1.0, throttled=True)
        self.assertEqual(self.ensure(app, IMAGINE, 1, "xl")[0], "launched", "an empty group takes one host of any size")
        outcome, log = self.ensure(app, IMAGINE, 2, "s")
        self.assertEqual(outcome, "cap")
        self.assertIn("at its group's throttled cap of 26 vCPUs (64 in use across budget imagine, an s runner needs 8); job 2 waits"
                      " (throttled, budget imagine at $1.00 of $40.00)", log)
        # Not listed yet, the xl still counts by its claim: the group is not empty.
        app, ec2 = load_budget_app({"imagine": small, "dolphin": small})
        ec2.listing_lags = True
        bucket(app, "imagine", 1.0, throttled=True)
        self.assertEqual(self.ensure(app, IMAGINE, 1, "l")[0], "launched")
        self.assertEqual(self.ensure(app, IMAGINE, 2, "l")[0], "cap")
        # At $50 a day an l and an xl each fit on their own, and an xl fits beside an s.
        app, ec2 = load_budget_app()
        bucket(app, "imagine", 1.0, throttled=True)
        self.assertEqual([self.ensure(app, IMAGINE, j, z)[0] for j, z in enumerate(["xl", "s", "s"])], ["launched", "launched", "cap"])

    def test_the_dolphin_repos_share_the_throttled_cap(self):
        # dolphin-labs holds 64 of the group's 68 throttled vCPUs; dolphin-films, holding nothing of its own cap of 2, waits.
        app, ec2 = load_budget_app()
        ec2.instances += aged(DOLPHIN, ["s"] * 8, 5)
        bucket(app, "dolphin", 5.0, throttled=True, rate=8 * RATE["s"])
        outcome, log = self.ensure(app, FILMS, 9, "s")
        self.assertEqual(outcome, "cap")
        self.assertIn("dolphin-labs-hq/dolphin-films: at its group's throttled cap of 68 vCPUs (64 in use across budget dolphin, "
                      "an s runner needs 8); job 9 waits (throttled", log)
        # A launch of dolphin-labs' that EC2 does not list yet counts too (its claim), for the other repos.
        app, ec2 = load_budget_app()
        ec2.listing_lags = True
        bucket(app, "dolphin", 5.0, throttled=True)
        self.assertEqual(self.ensure(app, DOLPHIN, 1, "xl")[0], "launched")
        self.assertEqual(self.ensure(app, FILMS, 2, "s")[0], "cap", "64 claimed by dolphin-labs + 8 passes 68")
        # In burst the same hosts hold nothing back: the cap is the throttled mode's.
        app, ec2 = load_budget_app()
        ec2.instances += aged(DOLPHIN, ["s"] * 8, 5)
        self.assertEqual(self.ensure(app, FILMS, 9, "s")[0], "launched")

    def test_queued_delivery_cannot_take_capacity_reserved_by_another_repos_reconcile(self):
        app, ec2 = load_budget_app()
        ec2.instances += aged(DOLPHIN, ["l"], 1)
        bucket(app, "dolphin", 5, throttled=True)
        labels = ["self-hosted", "dolphin", "xl"]
        app.github.runs[FILMS, "queued"] = [901]
        app.github.jobs[901] = [{"id": 870, "status": "queued", "labels": labels}]
        app.github.created[870] = (NOW - timedelta(hours=2)).isoformat()
        cfg = BUDGET_REPOS[FILMS]
        self.assertEqual(app.reconcile(FILMS, cfg, SUBNETS)["outcomes"], {"cap": 1})
        # A newer job has a *lower* ID. On a cold controller, only DynamoDB carries the reservation.
        fresh, ec2new = load_budget_app()
        fresh.now = app.now
        fresh.fake_dynamo.waiting = dict(app.fake_dynamo.waiting)
        fresh.github.created = dict(app.github.created)
        fresh.fake_dynamo.buckets = dict(app.fake_dynamo.buckets)
        ec2new.instances = list(ec2.instances)
        delivery = {"repo": DOLPHIN, "action": "queued", "workflow_job": {
            "id": 67, "labels": ["self-hosted", "dolphin", "l"]}}
        self.assertEqual(fresh.handler(delivery, None)["outcome"], "cap")
        self.assertFalse(ec2new.launched)
        self.assertEqual(ec2new.instances[0]["State"]["Name"], "running")
        ec2new.instances[0]["State"]["Name"] = "terminated"
        self.assertEqual(fresh.handler(delivery, None)["outcome"], "cap")
        self.assertEqual(self.ensure(fresh, FILMS, 870, "xl")[0], "launched")
        self.assertEqual([fresh.tag(i, "JobId") for i in ec2new.instances if
                          i["State"]["Name"] in fresh.LIVE_STATES], ["870"])

    def test_reconcile_serves_the_reserved_job_even_outside_its_workflow_scan(self):
        for listed in (True, False):
            with self.subTest(reserved_job_listed=listed):
                app, ec2 = load_budget_app()
                bucket(app, "dolphin", 5, throttled=True)
                ec2.instances += aged(FILMS, ["xl"], 1)
                labels = ["self-hosted", "dolphin", "l"]
                app.github.created[90] = (NOW - timedelta(hours=2)).isoformat()
                app.github.job_details[90] = {"labels": labels}
                self.assertEqual(self.ensure(app, DOLPHIN, 90, "l")[0], "cap")
                # 32 of 68 vCPUs in use: either l fits, but the younger job cannot take the owner's share.
                ec2.instances = aged(FILMS, ["l"], 1)
                app.github.runs[DOLPHIN, "queued"] = [101, 102, 103]
                if not listed:
                    app.SCAN_CALL_BUDGET = 3
                app.github.jobs[101] = [{"id": 50, "status": "queued", "labels": labels}]
                app.github.jobs[103] = [{"id": 90, "status": "queued", "labels": labels}]
                app.LISTINGS.clear()   # an invocation of its own
                with mock.patch.object(app.time, "time", return_value=0):
                    result = app.reconcile(DOLPHIN, BUDGET_REPOS[DOLPHIN], SUBNETS)
                self.assertEqual(any("/runs/103/jobs?" in path for _, path, _ in app.github.calls), listed)
                self.assertEqual(result["outcomes"], {"launched": 1, "cap": 1})
                self.assertEqual([app.tag(h, "JobId") for h in ec2.instances if app.tag(h, "Repo") == DOLPHIN], ["90"])
                self.assertEqual(list(app.fake_dynamo.items), [(DOLPHIN, "90")], "kept until every listing in use shows its host")

    def test_queue_scan_only_prioritizes_a_live_matching_reservation_for_its_repo(self):
        for problem in ("expired", "sibling", "malformed", "assigned", "completed", "missing", "labels", "size"):
            with self.subTest(problem=problem):
                app, ec2 = load_budget_app()
                cfg = BUDGET_REPOS[DOLPHIN]
                ec2.instances += aged(FILMS, ["xl"], 1)
                bucket(app, "dolphin", 5, throttled=True)
                self.assertEqual(self.ensure(app, DOLPHIN, 90, "l")[0], "cap")
                row = app.fake_dynamo.waiting["waiting/dolphin"]
                labels = ["self-hosted", "dolphin", "l"]
                app.github.job_details[90] = {"labels": labels}
                app.github.runs[DOLPHIN, "queued"] = [101]
                app.github.jobs[101] = [{"id": 50, "status": "queued", "labels": labels}]
                if problem == "expired":
                    app.now = lambda: NOW + timedelta(seconds=app.GROUP_WAIT_SECONDS)
                elif problem == "sibling":
                    row["repo"]["S"] = FILMS
                elif problem == "malformed":
                    del row["created"]
                elif problem == "assigned":
                    app.github.job_details[90]["runner_name"] = "i-running"
                elif problem == "completed":
                    app.github.job_status[90] = "completed"
                elif problem == "missing":
                    original = app.github
                    def missing(method, path, pat):
                        if path.endswith("/jobs/90"):
                            raise urllib.error.HTTPError(path, 404, "gone", {}, None)
                        return original(method, path, pat)
                    app.github = missing
                elif problem == "labels":
                    app.github.job_details[90]["labels"] = ["ubuntu-latest"]
                elif problem == "size":
                    app.github.job_details[90]["labels"] = ["self-hosted", "dolphin", "s"]
                self.assertEqual(app.queued_jobs(DOLPHIN, cfg, "PAT"), [("50", "l")])

    def test_wait_releases_on_cancellation_or_expiry_and_an_older_waiter_wins(self):
        for release in ("cancel", "expire"):
            with self.subTest(release=release):
                app, ec2 = load_budget_app()
                bucket(app, "dolphin", 5, throttled=True)
                ec2.instances += aged(DOLPHIN, ["l"], 1)
                self.assertEqual(self.ensure(app, FILMS, 30, "xl")[0], "cap")
                app.github.created[40] = (NOW - timedelta(seconds=10)).isoformat()
                self.assertEqual(self.ensure(app, FILMS, 40, "xl")[0], "cap")
                self.assertEqual(app.fake_dynamo.waiting["waiting/dolphin"]["job"]["S"], "40")
                if release == "cancel":
                    app.github.job_status[40] = "completed"
                else:
                    app.now = lambda: NOW + timedelta(seconds=app.GROUP_WAIT_SECONDS + 1)
                self.assertEqual(self.ensure(app, DOLPHIN, 50, "l")[0], "launched")

    def test_job_that_exceeds_its_own_vcpu_cap_cannot_reserve_the_group(self):
        app, ec2 = load_budget_app()
        ec2.instances += aged(DOLPHIN, ["l"], 1)
        bucket(app, "dolphin", 5, throttled=True)
        cfg = dict(BUDGET_REPOS[FILMS], max_vcpus=32)
        self.assertEqual(app.ensure_runner(FILMS, cfg, SUBNETS, "PAT", "10", "xl", [])[0], "cap")
        self.assertFalse(app.fake_dynamo.waiting)
        self.assertEqual(self.ensure(app, DOLPHIN, 11, "l")[0], "launched")

    def test_a_younger_job_can_use_capacity_beyond_the_reservation(self):
        g = dict(GROUPS, dolphin=dict(GROUPS["dolphin"], throttled_vcpus=80))
        app, ec2 = load_budget_app(g)
        ec2.instances += aged(DOLPHIN, ["l"], 1)
        bucket(app, "dolphin", 5, throttled=True)
        self.assertEqual(self.ensure(app, FILMS, 7, "xl")[0], "cap")
        ec2.instances[0]["State"]["Name"] = "terminated"
        self.assertEqual(self.ensure(app, DOLPHIN, 8, "s")[0], "launched")
        self.assertEqual(self.ensure(app, FILMS, 7, "xl")[0], "launched")

    def test_a_group_whose_only_repo_is_gated_off_has_no_bucket_and_withholds_no_total(self):
        # constellation's group is in BUDGET_GROUPS from the first apply, while constellation_token_ready keeps the repo out
        # of REPOS: no bucket is read or written for it, no metric is published for it, and the Repo=ALL total still is.
        app, ec2 = load_budget_app(dict(GROUPS, constellation=dict(GROUP, throttled_vcpus=74)))
        self.reconcile(app)
        self.assertEqual(sorted(set(app.fake_dynamo.bucket_reads)), ["dolphin", "imagine"])
        self.assertNotIn("constellation", app.fake_dynamo.buckets)
        _, data = app.fake_cloudwatch.metrics[-1]
        self.assertNotIn("constellation", {d["Dimensions"][0]["Value"] for d in data})
        self.assertIn({"Name": "Repo", "Value": "ALL"}, [d["Dimensions"][0] for d in data if d["MetricName"] == "LiveRunners"])

    def test_colton_games_is_in_no_bucket_and_keeps_its_own_cap(self):
        app, ec2 = load_budget_app()
        ec2.instances += aged(COLTON, ["xl"] * 3, 5)
        app.github.runs[(COLTON, "queued")] = [1]
        app.github.jobs[1] = [{"id": 31, "status": "queued", "labels": ["self-hosted", "cc-games", "s"]}]
        _, log = self.reconcile(app)
        self.assertIn("CoderColton/colton-games: at its cap of 3 runners; job 31 waits\n", log)
        self.assertEqual(sorted(set(app.fake_dynamo.bucket_reads)), ["dolphin", "imagine"])
        _, data = app.fake_cloudwatch.metrics[-1]
        self.assertEqual({d["Dimensions"][0]["Value"] for d in data if d["MetricName"] == "BucketLevelUsd"}, {"imagine", "dolphin"})
        self.assertEqual(ec2.launched, [])

    def test_throttling_never_terminates_a_running_host(self):
        app, ec2 = load_budget_app()
        busy = aged(IMAGINE, ["s"] * 20, 30)                            # 20 hosts, past the throttled cap of 8
        ec2.instances += busy
        app.github.runners[IMAGINE] = {i["InstanceId"]: {"id": n, "name": i["InstanceId"], "busy": True, "status": "online",
                                                         "labels": [{"name": "imagine"}]} for n, i in enumerate(busy)}
        app.github.runs[(IMAGINE, "queued")] = [1]
        app.github.jobs[1] = [{"id": 41, "status": "queued", "labels": ["self-hosted", "imagine", "s"]}]
        bucket(app, "imagine", 5.0, at=NOW - timedelta(minutes=2), throttled=True, rate=20 * RATE["s"])
        result, log = self.reconcile(app)
        self.assertEqual(ec2.terminated, [])
        self.assertEqual(ec2.launched, [])
        self.assertIn("at its cap of 8 runners; job 41 waits (throttled", log)
        self.assertEqual([r["live"] for r in result if r["repo"] == IMAGINE], [20])

    def test_each_group_publishes_its_level_its_mode_and_its_7_day_spend(self):
        app, ec2 = load_budget_app()
        ec2.instances += aged(IMAGINE, ["l"], 120)
        recent = str(int(NOW.timestamp() - 86400) // 3600 * 3600)
        bucket(app, "imagine", 20.0, at=NOW - timedelta(hours=1), rate=RATE["l"], spend={recent: 40.0})
        self.reconcile(app)
        _, data = app.fake_cloudwatch.metrics[-1]
        got = {(d["MetricName"], d["Dimensions"][0]["Value"]): d["Value"] for d in data if d["Dimensions"][0]["Name"] == "Group"}
        self.assertAlmostEqual(got[("BucketLevelUsd", "imagine")], 20 + REFILL_H - RATE["l"], places=3)
        self.assertAlmostEqual(got[("SpendUsd7d", "imagine")], 40 + RATE["l"], places=3)
        self.assertEqual((got[("Throttled", "imagine")], got[("Throttled", "dolphin")]), (0, 0))
        self.assertEqual(got[("BucketLevelUsd", "dolphin")], 100.0)


class BudgetTerraformTests(unittest.TestCase):
    def test_dolphin_launch_week_and_standing_budgets_are_scoped_to_the_shared_dolphin_group(self):
        groups = re.search(r"runner_budget_groups = \{(.*?)\n  \}", APP_TF, re.S).group(1)
        self.assertIn('imagine = { daily_usd = 50, repos = ["ejc3/imagine"] }', groups)
        # Doubled for the dolphin group alone on 2026-12-02: its burst ceiling (128 hosts, 1,024 vCPUs) and budget.
        self.assertRegex(groups, r'dolphin = \{\s+(?:#[^\n]*\n\s+)*burst_max\s+= 128\s+burst_max_vcpus = 1024\s+'
                                 r'(?:#[^\n]*\n\s+)*daily_usd = 240\s+launch_week = \{\s+'
                                 r'start\s+= "2026-11-28T17:04:30Z"\s+end\s+= "2026-12-05T17:04:30Z"\s+'
                                 r'daily_usd = 384\s+\}\s+repos\s+= concat\(local.dolphin_runner_pool_repos, '
                                 r'\["dolphin-labs-hq/dolphin-family"\]\)')
        pool = re.search(r"dolphin_runner_pool_repos = concat\(\[(.*?)\], keys\(local.dolphin_runner_pool_expansion_active\)\)", APP_TF, re.S)
        self.assertEqual(set(re.findall(r'"([^"]+)"', pool.group(1))), {DOLPHIN, FILMS, "dolphin-labs-hq/dolphin-maps"})
        self.assertNotIn(COLTON, groups)
        defaults = dict(re.findall(r"^\s+(\w+)\s+= ([\d.]+)", re.search(r"runner_budget_defaults = \{(.*?)\n  \}", APP_TF, re.S).group(1), re.M))
        self.assertEqual(defaults, {"capacity_days": "2", "burst_max": "64", "burst_max_vcpus": "512", "lookahead_hours": "2",
                                    "reserve_fraction": "0.15", "resume_fraction": "0.30", "throttled_alarm_hours": "8"})
        rows = dict(re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*(\{ label[^\n]*\})', APP_TF, re.M))
        for repo, mx, throttled in ((DOLPHIN, 128, 8), (FILMS, 64, 2), ("dolphin-labs-hq/dolphin-maps", 64, 2),
                                    ("dolphin-labs-hq/dolphin-family", 64, 2), (IMAGINE, 64, 8)):
            self.assertIn(f"max = {mx}, throttled_max = {throttled}", rows[repo], repo)

    def test_the_cost_constants_are_stated_with_their_sources_and_passed_to_the_controller(self):
        cost = re.search(r"runner_cost = \{(.*?)\n  \}", APP_TF, re.S).group(1)
        self.assertIn("vcpu_hour_usd = 0.027", cost)
        self.assertIn("host_hour_usd = 0.016", cost)
        # Ohio's own prices, below the two above: those are the dearest region's, which throttled_vcpus and a host in an
        # unknown region rest on. Every key is a region the pools launch in: a misspelt one would silently price nothing.
        regions = {r: (float(v), float(h)) for r, v, h in re.findall(r'^\s+"([^"]+)" = \[([\d.]+), ([\d.]+)\]', cost, re.M)}
        self.assertEqual(regions, {"us-east-2": (0.022, 0.014)})
        self.assertTrue(all(v <= 0.027 and h <= 0.016 for v, h in regions.values()))
        launched = re.search(r"runner_app_regions = \[(.*?)\]", APP_TF).group(1)
        self.assertLessEqual(regions.keys(), set(re.findall(r'"([^"]+)"', launched)))
        for source in ("describe-spot-price-history", "$0.005/h", "$0.096/GB-month", "$0.08/GB-month"):
            self.assertIn(source, cost)
        env = re.search(r"runner_app_env = var\.enable_github_runner \? \{(.*?)\n  \} : \{\}", APP_TF, re.S).group(1)
        self.assertIn("VCPU_HOUR_USD = tostring(local.runner_cost.vcpu_hour_usd)", env)
        self.assertIn("HOST_HOUR_USD = tostring(local.runner_cost.host_hour_usd)", env)
        self.assertIn("REGION_COST   = jsonencode(local.runner_cost.regions)", env)
        self.assertIn("BUDGET_TABLE = aws_dynamodb_table.runner_app_budget[0].name", env)
        for name in ("runner_app", "runner_app_reconcile"):
            fn = re.search(rf'resource "aws_lambda_function" "{name}" \{{.*?\n\}}', APP_TF, re.S).group()
            self.assertIn("variables = local.runner_app_env", fn, name)
        self.assertRegex(APP_TF, r'budget_group\s+= lookup\(local.runner_app_budget_group, repo, ""\)')

    def test_the_throttled_vcpu_cap_is_the_refill_rate_less_the_throttled_hosts_overhead(self):
        budget = re.search(r"runner_budget = \{ for name, g in local.runner_budget_groups : name => merge\(.*?\n  \}\) \}", APP_TF, re.S).group()
        self.assertIn("sum(concat([0], [for r in g.repos : try(local.runner_app_repos[r].throttled_max, 0)])) "
                      "* local.runner_cost.host_hour_usd", APP_TF)
        for dollars in ("g.daily_usd", "g.launch_week.daily_usd"):
            self.assertIn(f"throttled_vcpus = max(0, floor(({dollars} / 24 - local.runner_budget_host_cost[name]) "
                          "/ local.runner_cost.vcpu_hour_usd))", budget)
        env = re.search(r"runner_app_env = var\.enable_github_runner \? \{(.*?)\n  \} : \{\}", APP_TF, re.S).group(1)
        self.assertIn("throttled_vcpus = g.throttled_vcpus", env)
        self.assertIn("g.launch_week == null ? {} : { launch_week = g.launch_week }", env)
        self.assertNotIn("throttled_max_vcpus", APP_TF, "the throttled vCPU cap is the group's, not a repo's")

    def test_the_bucket_table_and_the_controllers_access_to_it(self):
        table = re.search(r'resource "aws_dynamodb_table" "runner_app_budget" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('hash_key     = "group"', table)
        policy = re.search(r'resource "aws_iam_role_policy" "runner_app_lambda" \{.*?\n\}', APP_TF, re.S).group()
        stmt = policy.split('Sid      = "BudgetBuckets"', 1)[1].split("},", 1)[0]
        self.assertIn('Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]', stmt)
        self.assertIn("Resource = aws_dynamodb_table.runner_app_budget[0].arn", stmt)

    def test_each_group_alarms_when_throttled_too_long_and_when_a_week_costs_more_than_its_budget(self):
        throttled = re.search(r'resource "aws_cloudwatch_metric_alarm" "runner_budget_throttled" \{.*?\n\}', APP_TF, re.S).group()
        for line in ('metric_name         = "Throttled"', "dimensions          = { Group = each.key }", "period              = 3600",
                     "evaluation_periods  = 24", "datapoints_to_alarm = each.value.throttled_alarm_hours + 1",
                     'statistic           = "Average"', "threshold           = 0.5"):
            self.assertIn(line, throttled)
        weekly = re.search(r'resource "aws_cloudwatch_metric_alarm" "runner_budget_weekly" \{.*?\n\}', APP_TF, re.S).group()
        for line in ('metric_name         = "SpendUsd7d"', "dimensions          = { Group = each.key }",
                     "threshold           = 7 * each.value.daily_usd", 'statistic           = "Maximum"'):
            self.assertIn(line, weekly)
        source = APP.read_text()
        for metric in ("BucketLevelUsd", "Throttled", "SpendUsd7d"):
            self.assertIn(f"'MetricName': '{metric}', 'Dimensions': dims", source)
        self.assertIn("dims = [{'Name': 'Group', 'Value': state['group']}]", source)
        # The per-repo alarms watch the burst ceilings: a burst within them is the bucket's to allow.
        self.assertIn("peak_max = contains(keys(local.runner_app_budget_group), repo) ? min(c.max, local.runner_budget[local.runner_app_budget_group[repo]].burst_max) : c.max", APP_TF)


class ConstellationTests(unittest.TestCase):
    """ejc3/constellation, served the way ejc3/imagine is: its own label, registration, token, caps and budget bucket."""

    def deliver(self, app, repo, labels, job=21):
        return app.handler({"repo": repo, "action": "queued", "workflow_job": {"id": job, "labels": list(labels)}}, None)

    def served(self):
        tokens = {f"github-runner/repo-pat/{r}": f"PAT-{r.split('/')[1].upper()}" for r in (COLTON, DOLPHIN, IMAGINE, CONSTELLATION)}
        app, ec2, ssm, secrets = load_app(tokens=tokens)
        patch = mock.patch.dict(os.environ, {"REPOS": json.dumps(dict(REPOS, **{CONSTELLATION: CONSTELLATION_CFG}))})
        patch.start()
        self.addCleanup(patch.stop)
        return app, ec2, secrets

    def test_an_xl_job_gets_a_64_vcpu_host_registered_to_constellation_alone(self):
        app, ec2, secrets = self.served()
        self.assertEqual(self.deliver(app, CONSTELLATION, ("self-hosted", "constellation", "xl"))["outcome"], "launched")
        (kw,) = ec2.launched
        self.assertEqual(kw["InstanceType"], "c7a.16xlarge")
        tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}
        self.assertEqual((tags["Repo"], tags["JobId"], tags["Size"], tags["Vcpus"]), (CONSTELLATION, "21", "xl", "64"))
        self.assertIn(("POST", f"/repos/{CONSTELLATION}/actions/runners/registration-token", "PAT-CONSTELLATION"), app.github.calls)
        self.assertEqual(secrets.read, [f"github-runner/repo-pat/{CONSTELLATION}"])
        self.assertFalse([c for c in app.github.calls if not c[1].startswith(f"/repos/{CONSTELLATION}/")], app.github.calls)
        script = launch_script(kw)
        self.assertIn(f"REPO='{CONSTELLATION}'", script)
        self.assertIn("LABELS='constellation,xl'", script)

    def test_its_labels_and_imagines_never_select_each_other_nor_fcvms(self):
        app, ec2, _ = self.served()
        for repo, labels in ((CONSTELLATION, ("self-hosted", "imagine", "l")), (IMAGINE, ("self-hosted", "constellation", "l")),
                             (CONSTELLATION, ("self-hosted", "constellation", "ARM64")), (CONSTELLATION, ("self-hosted", "X64"))):
            self.assertEqual(self.deliver(app, repo, labels), {"ignored": "labels"}, (repo, labels))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.deliver(app, FCVM, ("self-hosted", "constellation", "xl")), {"ignored": "repo"})
        self.assertEqual(ec2.launched, [])

    def test_served_like_imagine_with_its_own_bucket_and_canonicals_image(self):
        rows = dict(re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*(\{ label[^\n]*\})', APP_TF, re.M))
        self.assertEqual(rows[CONSTELLATION], '{ label = "constellation", max = 64, throttled_max = 4 }')
        groups = re.search(r"runner_budget_groups = \{(.*?)\n  \}", APP_TF, re.S).group(1)
        self.assertIn('constellation = { daily_usd = 50, repos = ["ejc3/constellation"] }', groups)
        self.assertEqual(groups.count(CONSTELLATION), 1, "in one bucket only, its own")
        # Throttled, the group holds its refill's worth of vCPUs: floor((50 / 24 - 4 x 0.016) / 0.027) = 74.
        self.assertEqual(math.floor((50 / 24 - 4 * 0.016) / 0.027), 74)
        tokens = re.findall(r'"([^"]+/[^"]+)"', re.search(r"runner_extra_repos = \[([^\]]+)\]", REPOS_TF).group(1))
        self.assertIn(CONSTELLATION, tokens)


class RunnersAppTokenTests(unittest.TestCase):
    """The runners GitHub App: a pure-Python RS256 JWT that openssl verifies, an installation token narrowed to the one repo,
    reuse while it lasts, and the repo's own PAT whenever the app is not set up or minting fails."""

    @classmethod
    def setUpClass(cls):
        import subprocess, tempfile
        cls.dir = tempfile.mkdtemp()
        cls.pkcs1, cls.pkcs8, cls.pub = (os.path.join(cls.dir, n) for n in ("k1.pem", "k8.pem", "k.pub"))
        subprocess.run(["openssl", "genrsa", "-traditional", "-out", cls.pkcs1, "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-in", cls.pkcs1, "-out", cls.pkcs8], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", cls.pkcs1, "-pubout", "-out", cls.pub], check=True, capture_output=True)

    def verify(self, message, signature):
        import subprocess, tempfile
        with tempfile.NamedTemporaryFile(delete=False) as s:
            s.write(signature)
        r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", self.pub, "-signature", s.name], input=message, capture_output=True)
        os.unlink(s.name)
        return r.returncode == 0

    def test_rs256_verifies_with_openssl_for_both_key_formats(self):
        app, *_ = load_app()
        for path in (self.pkcs1, self.pkcs8):
            pem = open(path).read()
            self.assertTrue(self.verify(b"hello", app.rs256(b"hello", pem)), path)
            self.assertFalse(self.verify(b"hellO", app.rs256(b"hello", pem)), "a different message must not verify")
        self.assertIn("BEGIN RSA PRIVATE KEY", open(self.pkcs1).read(), "GitHub issues PKCS#1 keys")

    def test_the_jwt_is_signed_and_valid_nine_minutes(self):
        app, *_ = load_app()
        jwt = app.app_jwt(4242, open(self.pkcs1).read(), at=1_800_000_000)
        head, body, sig = jwt.split(".")
        pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
        self.assertEqual(json.loads(pad(body)), {"iat": 1_800_000_000 - 60, "exp": 1_800_000_000 + 540, "iss": "4242"})
        self.assertTrue(self.verify(f"{head}.{body}".encode(), pad(sig)))

    # What each installation covers, as GitHub reports it (account, selection, repositories): 777 is dolphin-labs-hq's,
    # with the three repos live today, 888 is ejc3's.
    SCOPES = {"777": ("dolphin-labs-hq", "selected", ["dolphin-labs-hq/dolphin-labs", "dolphin-labs-hq/dolphin-films",
                                                       "dolphin-labs-hq/dolphin-maps"]),
              "888": ("ejc3", "selected", ["ejc3/imagine"])}
    APP_INSTALLATION_REPOS = ["dolphin-labs-hq/dolphin-labs", "dolphin-labs-hq/dolphin-films", "dolphin-labs-hq/dolphin-maps",
                              "ejc3/imagine"]

    def app_with(self, secret_value, mint=None, scopes=None):
        tokens = {f"github-runner/repo-pat/{DOLPHIN}": "PAT-DOLPHIN", f"github-runner/repo-pat/{COLTON}": "PAT-COLTON",
                  f"github-runner/repo-pat/{IMAGINE}": "PAT-IMAGINE"}
        if secret_value is not None:
            tokens["github-app/runners"] = secret_value
        app, ec2, ssm, secrets = load_app(tokens=tokens)
        app.RUNNER_APP_SECRET = "github-app/runners"
        app._APP_TOKENS.clear()
        app._APP_SCOPE_OK.clear()
        # As in production, the controller's config names app_repo for the repos the app serves (not Colton's).
        served = {repo: dict(cfg, app_repo=repo if repo != COLTON else "") for repo, cfg in REPOS.items()}
        app.config = lambda: (served, SUBNETS)
        os.environ["APP_INSTALLATION_REPOS"] = json.dumps(self.APP_INSTALLATION_REPOS)
        scopes = scopes or self.SCOPES
        calls, scope_calls, probed = [], [], []

        def github(method, path, pat, body=None):
            installation = path.split("/")[3] if path.startswith("/app/installations/") else None
            if method == "GET" and path.startswith("/app/installations/"):
                scope_calls.append(path)
                return {"account": {"login": scopes[installation][0]}, "repository_selection": scopes[installation][1]}
            if method == "DELETE" and path == "/installation/token":
                scope_calls.append(path)
                self.assertEqual(pat, "ghs_probe", "only the listing token is revoked")
                return {}
            if method == "POST" and path.endswith("/access_tokens") and "repositories" not in (body or {}):
                scope_calls.append(path)
                self.assertEqual(body, {"permissions": {"metadata": "read"}}, "the listing token reads metadata only")
                probed.append(installation)
                return {"token": "ghs_probe"}
            if method == "GET" and path.startswith("/installation/repositories"):
                scope_calls.append(path)
                self.assertEqual(pat, "ghs_probe")
                names = scopes[probed[-1]][2]
                return {"total_count": len(names), "repositories": [{"full_name": n, "name": n.split("/")[1]} for n in names]}
            calls.append((method, path, body))
            if mint is not None:
                return mint(method, path, pat, body)
            return {"token": "ghs_minted", "expires_at": "2099-01-01T00:00:00Z"}
        app.github = github
        app.scope_calls = scope_calls
        return app, calls, secrets

    def creds(self):
        return json.dumps({"app_id": 9, "private_key": open(self.pkcs1).read(), "installations": {"dolphin-labs-hq": 777}})

    def test_the_rerun_token_is_minted_apart_with_actions_write_alone(self):
        refused = []

        def mint(method, path, pat, body):
            if body["permissions"].get("actions") == "write":
                refused.append(body)
                raise urllib.error.HTTPError(path, 422, "The permissions requested are not granted", {}, None)
            return {"token": "ghs_launch", "expires_at": "2099-01-01T00:00:00Z"}
        app, calls, _ = self.app_with(self.creds(), mint=mint)
        cfg = dict(REPOS[DOLPHIN], app_repo=DOLPHIN)
        self.assertEqual(app.repo_pat(cfg), "ghs_launch")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app.repo_pat(cfg, app.RERUN_TOKEN_PERMISSIONS), "PAT-DOLPHIN",
                             "an app without Actions write falls back to the repo's own token for reruns")
        self.assertEqual(refused, [{"repositories": ["dolphin-labs"], "permissions": {"actions": "write", "metadata": "read"}}])
        self.assertEqual(app.repo_pat(cfg), "ghs_launch", "the launch token is cached apart and untouched")

    def test_an_app_repo_gets_a_narrowed_installation_token_reused_while_it_lasts(self):
        app, calls, _ = self.app_with(self.creds())
        cfg = dict(REPOS[DOLPHIN], app_repo=DOLPHIN)
        self.assertEqual(app.repo_pat(cfg), "ghs_minted")
        self.assertEqual(app.repo_pat(cfg), "ghs_minted")
        self.assertEqual(len(calls), 1, "the token is reused, not minted per call")
        method, path, body = calls[0]
        self.assertEqual((method, path), ("POST", "/app/installations/777/access_tokens"))
        self.assertEqual(body, {"repositories": ["dolphin-labs"], "permissions": {"administration": "write", "actions": "read", "metadata": "read"}})

    def test_without_the_app_secret_value_the_repo_pat_is_used(self):
        app, calls, _ = self.app_with(None)
        self.assertEqual(app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN)), "PAT-DOLPHIN")
        self.assertEqual(calls, [])

    def test_an_owner_without_an_installation_uses_its_pat(self):
        app, calls, _ = self.app_with(self.creds())
        self.assertEqual(app.repo_pat(dict(REPOS[COLTON], app_repo=COLTON)), "PAT-COLTON")
        self.assertEqual(calls, [])

    def test_imagine_uses_its_pat_until_the_app_has_an_ejc3_installation_then_a_token_for_imagine_only(self):
        # The app is installed on dolphin-labs-hq only until the operator installs it on ejc3: until then Imagine's PAT.
        app, calls, _ = self.app_with(self.creds())
        self.assertEqual(app.repo_pat(dict(REPOS[IMAGINE], app_repo=IMAGINE)), "PAT-IMAGINE")
        self.assertEqual(calls, [])
        both = json.dumps({"app_id": 9, "private_key": open(self.pkcs1).read(),
                           "installations": {"dolphin-labs-hq": 777, "ejc3": 888}})
        app, calls, _ = self.app_with(both)
        self.assertEqual(app.repo_pat(dict(REPOS[IMAGINE], app_repo=IMAGINE)), "ghs_minted")
        ((method, path, body),) = calls
        self.assertEqual((method, path), ("POST", "/app/installations/888/access_tokens"))
        self.assertEqual(body["repositories"], ["imagine"], "narrowed to imagine, never every ejc3 repository")

    def test_an_ejc3_installation_selecting_imagine_and_constellation_mints_a_token_for_each_alone(self):
        # What the operator installs on ejc3 (GITHUB-RUNNERS.md, "ejc3/constellation"): only imagine and constellation.
        # The allowed set is runner-app.tf's own list, so dropping constellation from it would refuse this installation.
        scopes = dict(self.SCOPES, **{"888": ("ejc3", "selected", ["ejc3/imagine", CONSTELLATION])})
        both = json.dumps({"app_id": 9, "private_key": open(self.pkcs1).read(),
                           "installations": {"dolphin-labs-hq": 777, "ejc3": 888}})
        app, calls, _ = self.app_with(both, scopes=scopes)
        listed = re.findall(r'"([^"]+)"', re.search(r"runner_app_github_app_repos = concat\(\s*\[(.*?)\]", APP_TF).group(1))
        os.environ["APP_INSTALLATION_REPOS"] = json.dumps(listed)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(app.repo_pat(dict(CONSTELLATION_CFG, app_repo=CONSTELLATION)), "ghs_minted", out.getvalue())
            self.assertEqual(app.repo_pat(dict(REPOS[IMAGINE], app_repo=IMAGINE)), "ghs_minted", out.getvalue())
        self.assertEqual([(m, p, b["repositories"]) for m, p, b in calls],
                         [("POST", "/app/installations/888/access_tokens", ["constellation"]),
                          ("POST", "/app/installations/888/access_tokens", ["imagine"])])

    def test_a_failed_mint_falls_back_to_the_pat_and_says_why(self):
        def mint(*a):
            raise RuntimeError("GitHub 502")
        app, calls, _ = self.app_with(self.creds(), mint)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN)), "PAT-DOLPHIN")
        self.assertIn("runners app token failed", out.getvalue())

    def test_a_repo_without_app_repo_never_reads_the_app_secret(self):
        app, calls, secrets = self.app_with(self.creds())
        self.assertEqual(app.repo_pat(REPOS[DOLPHIN]), "PAT-DOLPHIN")
        self.assertNotIn("github-app/runners", secrets.read)
        self.assertEqual(calls, [])

    def test_an_installation_on_all_repositories_is_refused_and_the_pat_used(self):
        # GitHub's default choice when installing an app: every repository of the owner, ejc3/aws included.
        scopes = dict(self.SCOPES, **{"777": ("dolphin-labs-hq", "all", ["dolphin-labs-hq/dolphin-labs", "dolphin-labs-hq/dolphin-aws"])})
        app, calls, _ = self.app_with(self.creds(), scopes=scopes)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN)), "PAT-DOLPHIN")
        self.assertEqual(calls, [], "no administration token is minted from it")
        self.assertIn("covers all repositories", out.getvalue())

    def test_an_installation_that_also_selects_another_repository_is_refused(self):
        scopes = dict(self.SCOPES, **{"888": ("ejc3", "selected", ["ejc3/imagine", "ejc3/aws"])})
        both = json.dumps({"app_id": 9, "private_key": open(self.pkcs1).read(),
                           "installations": {"dolphin-labs-hq": 777, "ejc3": 888}})
        app, calls, _ = self.app_with(both, scopes=scopes)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(app.repo_pat(dict(REPOS[IMAGINE], app_repo=IMAGINE)), "PAT-IMAGINE")
        self.assertEqual(calls, [])
        self.assertIn("also covers ['ejc3/aws']", out.getvalue())

    def test_the_scope_check_runs_once_an_hour_per_installation(self):
        app, calls, _ = self.app_with(self.creds())
        cfg = dict(REPOS[DOLPHIN], app_repo=DOLPHIN)
        self.assertEqual(app.repo_pat(cfg), "ghs_minted")
        self.assertEqual(len(app.scope_calls), 4, "installation, listing token, listing, revoke")
        self.assertEqual(app.scope_calls[-1], "/installation/token")
        app._APP_TOKENS.clear()
        self.assertEqual(app.repo_pat(cfg), "ghs_minted")
        self.assertEqual(len(app.scope_calls), 4, "the passed check is remembered")
        app._APP_TOKENS.clear()
        app._APP_SCOPE_OK[(777, "dolphin-labs-hq")] = (0, None)  # the hour is up
        self.assertEqual(app.repo_pat(cfg), "ghs_minted")
        self.assertEqual(len(app.scope_calls), 8, "and checked again once it expires")

    def test_a_covered_repo_whose_gate_is_off_does_not_make_the_installation_too_broad(self):
        # dolphin-maps' token gate off (it is then missing from REPOS), while the installation still selects it.
        app, calls, _ = self.app_with(self.creds())
        app.config = lambda: ({DOLPHIN: dict(REPOS[DOLPHIN], app_repo=DOLPHIN)}, SUBNETS)
        self.assertEqual(app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN)), "ghs_minted")

    def test_another_accounts_installation_is_refused_even_with_a_same_named_repository(self):
        both = json.dumps({"app_id": 9, "private_key": open(self.pkcs1).read(),
                           "installations": {"dolphin-labs-hq": 777, "ejc3": 888}})
        scopes = dict(self.SCOPES, **{"888": ("someone-else", "selected", ["someone-else/imagine"])})
        app, calls, _ = self.app_with(both, scopes=scopes)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(app.repo_pat(dict(REPOS[IMAGINE], app_repo=IMAGINE)), "PAT-IMAGINE")
        self.assertEqual(calls, [])
        self.assertIn("belongs to someone-else, not ejc3", out.getvalue())

    def test_a_passed_check_does_not_carry_over_to_another_owner_mapped_to_the_same_installation(self):
        # The same installation id recorded for two owners by mistake: dolphin-labs-hq's pass must not cover ejc3.
        same = json.dumps({"app_id": 9, "private_key": open(self.pkcs1).read(),
                           "installations": {"dolphin-labs-hq": 777, "ejc3": 777}})
        app, calls, _ = self.app_with(same)
        self.assertEqual(app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN)), "ghs_minted")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(app.repo_pat(dict(REPOS[IMAGINE], app_repo=IMAGINE)), "PAT-IMAGINE")
        self.assertIn("belongs to dolphin-labs-hq, not ejc3", out.getvalue())
        self.assertEqual(len(calls), 1, "no administration token minted for ejc3 from dolphin-labs-hq's installation")

    def test_a_passed_check_expires_before_the_token_it_allowed(self):
        # Tokens are reused until ten minutes of their hour are left; the pass must be shorter, so each mint re-checks.
        app, calls, _ = self.app_with(self.creds())
        self.assertEqual(app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN)), "ghs_minted")
        until, _ = app._APP_SCOPE_OK[(777, "dolphin-labs-hq")]
        self.assertLess(until - time.time(), 50 * 60)

    def test_a_refusal_is_remembered_rather_than_checked_on_every_call(self):
        scopes = dict(self.SCOPES, **{"777": ("dolphin-labs-hq", "all", ["dolphin-labs-hq/dolphin-labs"])})
        app, calls, _ = self.app_with(self.creds(), scopes=scopes)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN)), "PAT-DOLPHIN")
            first = len(app.scope_calls)
            self.assertEqual(app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN)), "PAT-DOLPHIN")
        self.assertEqual(len(app.scope_calls), first)
        self.assertEqual(calls, [])

    def test_running_out_of_time_is_not_swallowed(self):
        app, *_ = load_app()
        app.RUNNER_APP_SECRET = "github-app/runners"

        def boom(repo, permissions=None):
            raise app.OutOfTime("deadline")
        app.app_token = boom
        with self.assertRaises(app.OutOfTime):
            app.repo_pat(dict(REPOS[DOLPHIN], app_repo=DOLPHIN))


class RunnersAppTerraformTests(unittest.TestCase):
    TF = (ROOT / "runner-app.tf").read_text()

    def test_only_named_repos_may_take_app_tokens_and_expansion_has_no_pat(self):
        m = re.search(r"runner_app_github_app_repos = concat\(\s*\[(.*?)\],\s*keys\(local.dolphin_runner_pool_expansion\),\s*\)", self.TF)
        repos = re.findall(r'"([^"]+)"', m.group(1))
        self.assertEqual(sorted(repos), ["dolphin-labs-hq/dolphin-films", "dolphin-labs-hq/dolphin-labs", "dolphin-labs-hq/dolphin-maps",
                                         "ejc3/constellation", "ejc3/imagine"])
        expansion = set(re.findall(r'^\s+"([^"]+)"\s*=', re.search(
            r"dolphin_runner_pool_expansion = \{(.*?)\n  \}", self.TF, re.S).group(1), re.M))
        self.assertEqual(expansion, {"dolphin-labs-hq/dolphin-business", "dolphin-labs-hq/dolphin-cloud"})
        self.assertTrue(all(repo not in REPOS_TF for repo in expansion), "no expansion PAT containers")
        self.assertIn('app_repo = contains(local.runner_app_github_app_repos, repo) ? repo : ""', self.TF)
        self.assertRegex(self.TF, r'pat_secret\s+= contains\(keys\(local.dolphin_runner_pool_expansion\), repo\) '
                                  r'\? "" : "github-runner/repo-pat/\$\{repo\}"')

    def test_a_refused_installation_alarms(self):
        flt = self.TF[self.TF.index('resource "aws_cloudwatch_log_metric_filter" "runner_app_installation_refused"'):]
        self.assertIn('pattern        = "\\"refusing it\\""', flt)
        self.assertIn("log_group_name = aws_cloudwatch_log_group.runner_app[0].name", flt)
        self.assertIn('name  = "/aws/lambda/github-app-runner"', self.TF)
        self.assertIn("to       = aws_cloudwatch_log_group.runner_app[each.value]", self.TF, "the existing group is adopted (no function call: an import address may not have one)")
        imp = self.TF[self.TF.index("  for_each = var.enable_github_runner && contains("):]
        self.assertIn('contains(data.aws_cloudwatch_log_groups.runner_app.log_group_names, "/aws/lambda/github-app-runner")', imp.split("}")[0],
                      "only where the group exists and the runners are on")
        alarm = self.TF[self.TF.index('resource "aws_cloudwatch_metric_alarm" "runner_app_installation_refused"'):]
        self.assertIn('metric_name         = "InstallationRefused"', alarm)
        self.assertIn("alarm_actions       = [aws_sns_topic.cost_alerts.arn]", alarm)
        app_src = (ROOT / "runner-app" / "app_runner.py").read_text()
        self.assertIn("refusing it", app_src, "the filter matches the controller's own refusal message")

    def test_the_controller_knows_every_repo_the_app_may_cover_gates_or_not(self):
        self.assertIn("APP_INSTALLATION_REPOS = jsonencode(local.runner_app_github_app_repos)", self.TF)

    def test_only_the_app_controller_and_administration_can_read_the_repo_tokens(self):
        # fcvm's metal controller (runner_lambda) serves ejc3/fcvm with /github-runner/pat and never reads these.
        autoscale = (ROOT / "runner-autoscale.tf").read_text()
        self.assertNotIn("aws_secretsmanager_secret.github_runner_repo_pat", autoscale)
        policy = REPOS_TF[REPOS_TF.index('resource "aws_secretsmanager_secret_policy" "github_runner_repo_pat"'):]
        self.assertIn('"aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.runner_app_lambda[0].arn])', policy)
        self.assertNotIn("aws_iam_role.runner_lambda", policy)

    def test_the_controller_reads_the_app_secret_and_only_it_and_the_jumpboxes_can(self):
        self.assertIn("RUNNER_APP_SECRET = aws_secretsmanager_secret.github_app_runners[0].name", self.TF)
        self.assertIn("[aws_secretsmanager_secret.github_app_runners[0].arn])", self.TF)
        self.assertIn('"aws:PrincipalArn" = concat([aws_iam_role.runner_app_lambda[0].arn, aws_iam_role.runner_warm_tiny[0].arn, module.runner_keeper[0].desk_role_arn], local.github_admin_token_readers)', self.TF)
        self.assertIn('count                   = var.enable_github_runner ? 1 : 0\n  name                    = "github-app/runners"', self.TF)


# ---------------------------------------------------------------- prebuilt images (runner-app-image.tf)
ACCOUNT, CANONICAL = "123456789012", "099720109477"
IMAGE_PURPOSE = "github-app-runner-image"


def ami(image_id, created, owner=ACCOUNT, purpose=IMAGE_PURPOSE, name="imagine-runner", repo=IMAGINE,
        state="available", arch="x86_64"):
    tags = [{"Key": k, "Value": v} for k, v in (("Purpose", purpose), ("Image", name), ("Repo", repo)) if v is not None]
    return {"ImageId": image_id, "OwnerId": owner, "CreationDate": created, "State": state, "Architecture": arch,
            "RootDeviceName": "/dev/sda1", "Tags": tags}


def image_cfg(image="imagine-runner"):
    """Imagine's config as runner-app.tf passes it once it sets `image`."""
    return dict(REPOS[IMAGINE], image=image)


class PrebuiltImageTests(unittest.TestCase):
    """A repo that sets `image` boots the newest build of it made and tagged by this account's pipeline, for that repo;
    every other repo, and an opted-in repo with no such image, boots Canonical's Ubuntu 24.04."""

    def launch(self, app, cfg, repo=IMAGINE, job=31):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            outcome, _ = app.ensure_runner(repo, cfg, SUBNETS, "PAT", str(job), "s", [])
        return outcome, out.getvalue()

    def test_an_opted_in_repo_launches_the_newest_tagged_image_this_account_built_for_it(self):
        app, ec2, *_ = load_app()
        ec2.images = [ami("ami-old", "2026-10-05T09:20:00.000Z"), ami("ami-new", "2026-10-12T09:20:00.000Z"),
                      ami("ami-middle", "2026-10-08T09:20:00.000Z")]
        outcome, log = self.launch(app, image_cfg())
        self.assertEqual(outcome, "launched")
        (kw,) = ec2.launched
        self.assertEqual(kw["ImageId"], "ami-new")
        self.assertEqual(kw["BlockDeviceMappings"][0]["DeviceName"], "/dev/sda1")
        self.assertIn("launching from imagine-runner image ami-new", log)
        # Asked of EC2 as this account's own images, by the pipeline's tags, for this repo, available and x86.
        (query,) = ec2.image_queries
        self.assertEqual(query["Owners"], [ACCOUNT])
        filters = {f["Name"]: f["Values"] for f in query["Filters"]}
        self.assertEqual(filters, {"tag:Purpose": [IMAGE_PURPOSE], "tag:Image": ["imagine-runner"], "tag:Repo": [IMAGINE],
                                   "state": ["available"], "architecture": ["x86_64"]})

    def test_a_repo_that_has_not_opted_in_still_launches_canonicals_image(self):
        # The opt-in is per repo: with images on hand, the repo that names one gets it, and a repo that does not (another
        # repo, or Imagine's own entry without `image`) gets Canonical's, without listing any image.
        app, ec2, *_ = load_app()
        ec2.images = [ami("ami-new", "2026-10-12T09:20:00.000Z"), ami("ami-colton", "2026-10-12T09:20:00.000Z", repo=COLTON)]
        for repo, cfg in ((IMAGINE, image_cfg()), (IMAGINE, REPOS[IMAGINE]), (COLTON, REPOS[COLTON]),
                          (IMAGINE, image_cfg(image=""))):
            self.assertEqual(self.launch(app, cfg, repo=repo, job=len(ec2.launched) + 40)[0], "launched")
        self.assertEqual([kw["ImageId"] for kw in ec2.launched], ["ami-new"] + ["ami-canonical"] * 3)
        self.assertEqual(len(getattr(ec2, "image_queries", [])), 1, "only the opted-in launch lists images")

    def test_with_no_image_it_falls_back_to_canonicals_and_says_so(self):
        app, ec2, *_ = load_app()
        ec2.images = []
        outcome, log = self.launch(app, image_cfg())
        self.assertEqual(outcome, "launched")
        self.assertEqual(ec2.launched[0]["ImageId"], "ami-canonical")
        self.assertIn("no available imagine-runner image built by this account; launching Canonical's Ubuntu 24.04 instead", log)

    def test_an_image_that_cannot_be_listed_falls_back_to_canonicals_and_says_why(self):
        app, ec2, *_ = load_app()
        ec2.image_error = Refused("RequestLimitExceeded")
        outcome, log = self.launch(app, image_cfg())
        self.assertEqual((outcome, ec2.launched[0]["ImageId"]), ("launched", "ami-canonical"))
        self.assertIn("listing its imagine-runner images failed (Refused", log)

    def test_an_untagged_foreign_or_unfinished_image_is_never_chosen(self):
        # Every one of these is newer than the one good image, and the listing lets them all through: the controller's
        # own check still picks the good one, and with the good one gone, Canonical's.
        newer = "2026-10-14T09:20:00.000Z"
        decoys = [ami("ami-no-purpose", newer, purpose=None), ami("ami-fcvm-purpose", newer, purpose="github-runner"),
                  ami("ami-other-account", newer, owner="210987654321"), ami("ami-canonical-owner", newer, owner=CANONICAL),
                  ami("ami-other-name", newer, name="dolphin-runner"), ami("ami-other-repo", newer, repo=COLTON),
                  ami("ami-pending", newer, state="pending"), ami("ami-arm", newer, arch="arm64")]
        for ignore in (False, True):
            app, ec2, *_ = load_app()
            ec2.ignore_image_filters = ignore
            ec2.images = decoys + [ami("ami-good", "2026-10-01T09:20:00.000Z")]
            self.launch(app, image_cfg())
            ec2.images = decoys
            self.launch(app, image_cfg(), job=32)
            self.assertEqual([kw["ImageId"] for kw in ec2.launched], ["ami-good", "ami-canonical"], f"filters ignored: {ignore}")


class PrebuiltImageTerraformTests(unittest.TestCase):
    POLICY = re.search(r'resource "aws_iam_role_policy" "runner_app_lambda" \{.*?\n\}', APP_TF, re.S).group()

    def statement(self, sid):
        return self.POLICY.split(f'Sid      = "{sid}"', 1)[1].split("\n      },", 1)[0]

    def test_the_launch_policy_admits_only_this_accounts_images_with_the_pipelines_tag(self):
        stmt = self.statement("LaunchPrebuiltRunnerImages")
        self.assertIn('Action   = "ec2:RunInstances"', stmt)
        self.assertIn('Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}::image/*"]', stmt)
        self.assertIn('"ec2:Owner"               = data.aws_caller_identity.current.account_id', stmt)
        self.assertIn('"aws:ResourceTag/Purpose" = local.runner_app_image_purpose', stmt)
        self.assertNotIn("github-runner\"", stmt, "never fcvm's Purpose=github-runner images")
        # Every image statement is one of the two: Canonical's, or this account's tagged ones.
        image_statements = re.findall(r'Sid\s+= "([^"]+)"[^}]*?Resource\s+= \[for r in local\.runner_app_regions : "arn:aws:ec2:\$\{r\}::image/\*"\]', self.POLICY, re.S)
        self.assertNotIn("::image/", self.POLICY.replace('"arn:aws:ec2:${r}::image/*"', ""), "no image ARN outside the region list")
        self.assertEqual(image_statements, ["LaunchCanonicalImagesOnly", "LaunchPrebuiltRunnerImages"])
        image_tf = (ROOT / "runner-app-image.tf").read_text()
        self.assertIn('runner_app_image_purpose           = "github-app-runner-image"', image_tf)

    def test_image_is_optional_and_defaults_to_canonicals(self):
        config = re.search(r"runner_app_config = \{.*?\n  \}", APP_TF, re.S).group()
        self.assertIn('image      = try(c.image, "")', config)
        fn = re.search(r'resource "aws_lambda_function" "runner_app" \{.*?\n\}', APP_TF, re.S).group()
        self.assertIn('c.image == "" || try(local.runner_app_images[c.image].repo, "") == repo', fn,
                      "a plan refuses an image that is unknown or built for another repo")
        rows = dict(re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*(\{ label[^\n]*\})', APP_TF, re.M))
        # Each opted-in repo boots the image built for it; dolphin-family has no workflows yet and no image.
        images = {r: re.search(r'image = "([^"]+)"', row).group(1) for r, row in rows.items() if "image" in row}
        self.assertEqual(images, {IMAGINE: "imagine-runner", COLTON: "colton-games-runner",
                                  DOLPHIN: "dolphin-labs-runner", "dolphin-labs-hq/dolphin-films": "dolphin-films-runner",
                                  "dolphin-labs-hq/dolphin-maps": "dolphin-maps-runner"})

    def test_imagine_boots_its_prebuilt_image(self):
        rows = dict(re.findall(r'^\s+"([^"]+/[^"]+)"\s*=\s*(\{ label[^\n]*\})', APP_TF, re.M))
        self.assertIn('image = "imagine-runner"', rows[IMAGINE])
        image_tf = (ROOT / "runner-app-image.tf").read_text()
        self.assertIn('"imagine-runner" = {\n      repo   = "ejc3/imagine"', image_tf, "built for Imagine itself")


class BootstrapOnAPrebuiltImageTests(unittest.TestCase):
    """bootstrap.sh's install steps skip what a prebuilt image already has, and install it on Canonical's image."""

    def run_block(self, start, end, setup, stubs):
        text = BOOTSTRAP.read_text()
        block = text[text.index(start):text.index(end, text.index(start))]
        tmp = Path(tempfile.mkdtemp(prefix="bootstrap-block."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        (tmp / "bin").mkdir()
        for name, body in stubs.items():
            (tmp / "bin" / name).write_text("#!/bin/bash\n" + body)
            (tmp / "bin" / name).chmod(0o755)
        out = subprocess.run(["bash", "-c", "set -euo pipefail\n" + setup + "\n" + block], cwd=tmp, capture_output=True,
                             text=True, timeout=30, env={"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "T": str(tmp)})
        self.assertEqual(out.returncode, 0, out.stderr)
        return tmp

    def test_packages_are_installed_only_when_one_is_missing(self):
        log = 'echo "$(basename "$0") $*" >> "$T/calls"\n'
        start, end = "PACKAGES=(", "id -u runner"
        installed = {"dpkg-query": "echo 'install ok installed'\n", "apt-get": log}
        tmp = self.run_block(start, end, "", installed)
        self.assertFalse((tmp / "calls").exists(), "a prebuilt image runs no apt at all")
        missing = {"dpkg-query": '[ "${@: -1}" = jq ] && exit 1; echo "install ok installed"\n', "apt-get": log}
        tmp = self.run_block(start, end, "", missing)
        calls = (tmp / "calls").read_text().splitlines()
        self.assertEqual(calls[0], "apt-get update -q")
        self.assertTrue(calls[1].startswith("apt-get install -y -q python3-boto3 git curl jq"), calls)

    def test_the_runner_is_downloaded_unless_this_exact_version_is_there(self):
        text = BOOTSTRAP.read_text()
        version = re.search(r"^RUNNER_VERSION='([^']+)'$", text, re.M).group(1)
        start, end = 'if [ "$(cat "$DIR/.runner-version"', "# The tool cache lives"
        stubs = {"curl": 'echo "curl $*" >> "$T/calls"\n', "sha256sum": "cat >/dev/null\n", "tar": "true\n",
                 "chown": "true\n"}
        setup = (f"RUNNER_VERSION='{version}' RUNNER_SHA256=x DIR=$T/actions-runner\n"
                 'mkdir -p "$DIR/bin"; printf "#!/bin/bash\\necho deps >> $T/calls\\n" > "$DIR/bin/installdependencies.sh"; '
                 'chmod +x "$DIR/bin/installdependencies.sh"\n')
        for marker, downloads in ((version, False), ("2.300.0", True), (None, True)):
            write = f'echo {marker} > "$DIR/.runner-version"' if marker else "true"
            # A fresh download unpacks a new installdependencies.sh; the stub tar unpacks nothing, so put one back.
            stubs["tar"] = ('mkdir -p "$T/actions-runner/bin"; printf "#!/bin/bash\\necho deps >> $T/calls\\n" '
                            '> "$T/actions-runner/bin/installdependencies.sh"; chmod +x "$T/actions-runner/bin/installdependencies.sh"\n')
            tmp = self.run_block(start, end, setup + write, stubs)
            calls = (tmp / "calls").read_text().splitlines() if (tmp / "calls").exists() else []
            self.assertEqual(any(c.startswith("curl ") for c in calls), downloads, (marker, calls))
            self.assertEqual("deps" in calls, downloads, (marker, calls))
            self.assertEqual((tmp / "actions-runner" / ".runner-version").read_text().strip(), version)

    def test_a_prebuilt_images_tool_directories_go_first_on_the_jobs_path(self):
        text = BOOTSTRAP.read_text()
        start = text.index("if [ -s /etc/github-app-runner/path ]")
        block = text[start:text.index("\nfi\n", start) + len("\nfi\n")]
        tmp = Path(tempfile.mkdtemp(prefix="path."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        (tmp / "path").write_text("/home/runner/.cargo/bin\n/opt/node/bin\n")
        config_path = "/usr/local/sbin:/usr/local/bin:/usr/bin"
        for listed, expected in ((True, "/home/runner/.cargo/bin:/opt/node/bin:" + config_path), (False, config_path)):
            (tmp / ".path").write_text(config_path + "\n")
            (tmp / ".env").write_text("RUNNER_TOOL_CACHE=/opt/hostedtoolcache\n")
            script = block.replace("/etc/github-app-runner/path", str(tmp / "path") if listed else str(tmp / "absent"))
            subprocess.run(["bash", "-c", f"set -euo pipefail\nDIR={tmp}\n{script}"], check=True, timeout=30)
            self.assertEqual((tmp / ".path").read_text().strip(), expected, f"listed: {listed}")
            # The listener run.sh starts reads .env, and only runsvc.sh reads .path: the jobs' PATH is .env's.
            env_paths = [line[len("PATH="):] for line in (tmp / ".env").read_text().splitlines() if line.startswith("PATH=")]
            self.assertEqual(env_paths, [expected] if listed else [], f"listed: {listed}")
        self.assertLess(text.index("exec ./config.sh"), text.index("if [ -s /etc/github-app-runner/path ]"),
                        "config.sh writes .path; prepend after it")

    def test_prepare_only_installs_and_stops_before_registration_and_never_powers_off(self):
        text = BOOTSTRAP.read_text()
        stop = text.index('if [ "$PREPARE_ONLY" = 1 ]; then')
        self.assertLess(text.index('install -d -o runner -g runner "$WORK"'), stop)
        self.assertLess(stop, text.index("BOOTSTRAP_CREDENTIAL=$(python3"))
        self.assertIn("exit 0", text[stop:text.index("fi", stop)])
        self.assertIn("PREPARE_ONLY=${GITHUB_APP_RUNNER_PREPARE_ONLY:-0}", text)
        trap = text.index("trap 'sync; shutdown -h now' EXIT")
        self.assertIn('if [ "$PREPARE_ONLY" != 1 ]; then\n  trap', text[trap - 40:trap + 5])
        # User data for a job host never sets it: outside comments, it is only ever read.
        app, *_ = load_app()
        code = [l for l in app.user_data(IMAGINE, "imagine,s").splitlines() if not l.lstrip().startswith("#")]
        self.assertEqual([l for l in code if "GITHUB_APP_RUNNER_PREPARE_ONLY" in l],
                         ["PREPARE_ONLY=${GITHUB_APP_RUNNER_PREPARE_ONLY:-0}"])


if __name__ == "__main__":
    unittest.main(buffer=True)
