#!/usr/bin/env python3
"""Exercise the runner Lambdas' launch and queue-scan logic against fakes.

Why this exists: both Lambdas live as inline Python inside `runner-autoscale.tf`,
so nothing runs them before they are deployed. On 2026-08-07 that cost hours of
queued CI -- the x86 launcher retried one instance type forever because AWS
reports a spot capacity failure asynchronously and the fallback loop only
advanced on an exception, and the queue poll sampled five workflow runs when six
undrainable phantom runs were sitting at the head of the list.

This extracts the real heredoc bodies out of `runner-autoscale.tf` rather than
keeping a copy that can drift, and runs them with boto3, urllib and the clock
replaced by fakes. No AWS or GitHub credentials, and no network.

Run from the repo root:  python3 scripts/test-runner-lambdas.py
Exit code 1 if any case fails.
"""
import contextlib
import base64
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import sys
import textwrap
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

TF_FILE = Path(__file__).resolve().parent.parent / "runner-autoscale.tf"
FRONT_FILE = TF_FILE.parent / "runner-webhook-front.tf"
NOW = datetime(2026, 8, 7, 20, 0, 0, tzinfo=timezone.utc)
ACCOUNT_ID = "928413605543"
REGION = "us-west-1"
# LAUNCH_SUBNETS as Terraform renders it: us-west-1c first, then us-west-1a.
SUBNET_C = "subnet-usw1c"
SUBNET_A = "subnet-usw1a"
LAUNCH_SUBNETS = [
    {"subnet_id": SUBNET_C, "availability_zone": "us-west-1c"},
    {"subnet_id": SUBNET_A, "availability_zone": "us-west-1a"},
]


# --------------------------------------------------------------------------
# Loading the Lambda source out of the Terraform heredocs
# --------------------------------------------------------------------------

def extract_lambda_sources(path=None):
    """The `content = <<-EOF ... EOF` bodies of a Terraform file, in file order.

    Terraform strips the indentation of the least-indented line from a `<<-`
    heredoc, which is exactly what textwrap.dedent does, so the text handed to
    exec() here is byte-identical to the lambda_function.py that gets zipped.
    """
    lines = (path or TF_FILE).read_text().splitlines()
    sources, body, collecting = [], [], False
    for line in lines:
        if collecting:
            if line.strip() == "EOF":
                sources.append(textwrap.dedent("\n".join(body)))
                body, collecting = [], False
            else:
                body.append(line)
        elif re.match(r"^\s*content\s*=\s*<<-EOF\s*$", line):
            collecting = True
    return sources


class FakeEC2:
    """Just enough EC2 to drive the launcher and the reaper."""

    def __init__(self, instances=(), run_instances_errors=None, terminate_error=None,
                 lookup_error=None, journal=None, create_tags_error=None,
                 create_tags_reject_keys=None, images=(), deregister_error=None,
                 delete_snapshot_error=None, snapshots=()):
        self.instances = list(instances)
        # The image records a tag:Purpose lookup for unpublished runner images returns (the
        # cleanup function's prune). Every other DescribeImages keeps the one launch image.
        # Also every image of the account, for a DescribeImages with no filter at all.
        self.images = list(images)
        # The snapshots a DescribeSnapshots returns.
        self.snapshots = list(snapshots)
        self.deregister_error = deregister_error
        self.delete_snapshot_error = delete_snapshot_error
        self.run_instances_errors = run_instances_errors or {}
        # CreateTags rejected. With no reject_keys every write fails; with them,
        # only a write whose keys all fall inside the set fails, which models
        # the standalone RunnerSeenAt stamp failing while a LeaseExpires
        # renewal still lands (two calls, two fates).
        self.create_tags_error = create_tags_error
        self.create_tags_reject_keys = set(create_tags_reject_keys or ())
        # TerminateInstances rejected: an IAM change, DisableApiTermination, a
        # transient 5xx. The instance stays alive, so a poll that reports success
        # here would be claiming the fleet's lifetime bound took effect when it
        # did not.
        self.terminate_error = terminate_error
        # DescribeInstances(InstanceIds=...) failing. Distinct from "no such
        # instance": one is "could not ask", the other is "it is gone", and the
        # orphan phase deregisters on the second.
        self.lookup_error = lookup_error
        # Optional list shared with FakeGitHub, so the ORDER of AWS and GitHub work
        # within one invocation can be asserted. Phase order is a safety property
        # here: a Lambda timeout is not catchable, so anything unbounded that runs
        # ahead of the age sweep can stop the sweep happening at all.
        self.journal = journal if journal is not None else []
        self.calls = []

    def _matches(self, instance, filters):
        for f in filters:
            name, values = f["Name"], f["Values"]
            if name == "instance-state-name":
                if instance["State"]["Name"] not in values:
                    return False
            elif name.startswith("tag:"):
                key = name.split(":", 1)[1]
                tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
                if tags.get(key) not in values:
                    return False
        return True

    def describe_instances(self, **kw):
        self.calls.append(("describe_instances", kw))
        if "InstanceIds" in kw and self.lookup_error:
            raise self.lookup_error
        matched = [i for i in self.instances if self._matches(i, kw.get("Filters", []))]
        # get_instance_state() looks an instance up by id with no filters. Without
        # honouring InstanceIds every lookup would answer with the first instance in
        # the list, so a case about one runner would silently be answered by another.
        if "InstanceIds" in kw:
            matched = [i for i in matched if i["InstanceId"] in kw["InstanceIds"]]
        return {"Reservations": [{"Instances": matched}] if matched else []}

    def describe_images(self, **kw):
        self.calls.append(("describe_images", kw))
        purposes = [v for f in kw.get("Filters", []) if f["Name"] == "tag:Purpose" for v in f["Values"]]
        if "github-runner-candidate" in purposes and getattr(self, "prune_listing_error", None):
            raise self.prune_listing_error
        if "github-runner-candidate" in purposes or not kw.get("Filters"):
            return {"Images": list(self.images)}
        # The launch's runner image. A case sets runner_ami (None: this region has none)
        # or runner_ami_error on one region's fake.
        if getattr(self, "runner_ami_error", None):
            raise self.runner_ami_error
        ami = getattr(self, "runner_ami", "ami-test")
        return {"Images": [{"ImageId": ami, "CreationDate": "2026-08-01T00:00:00Z"}] if ami else []}

    def describe_snapshots(self, **kw):
        self.calls.append(("describe_snapshots", kw))
        return {"Snapshots": list(self.snapshots)}

    def deregister_image(self, **kw):
        self.calls.append(("deregister_image", kw))
        if self.deregister_error:
            raise self.deregister_error
        self.images = [image for image in self.images if image["ImageId"] != kw["ImageId"]]
        return {}

    def delete_snapshot(self, **kw):
        self.calls.append(("delete_snapshot", kw))
        if self.delete_snapshot_error:
            raise self.delete_snapshot_error
        if kw["SnapshotId"] in getattr(self, "refused_snapshots", ()):
            raise FakeClientError("InvalidSnapshot.InUse")
        return {}

    def run_instances(self, **kw):
        self.calls.append(("run_instances", kw))
        self.journal.append(f"ec2:run_instances:{kw['InstanceType']}")
        # Keyed by instance type (refused in every subnet) or by (subnet, type)
        # (refused in that subnet only): a spot pool is one type in one AZ.
        subnet = kw["NetworkInterfaces"][0]["SubnetId"]
        error = (self.run_instances_errors.get((subnet, kw["InstanceType"]))
                 or self.run_instances_errors.get(kw["InstanceType"]))
        if error:
            # A string is an error message; an exception (a FakeClientError) is raised as it is.
            raise error if isinstance(error, BaseException) else Exception(error)
        return {"Instances": [{"InstanceId": f"i-new-{kw['InstanceType']}"}]}

    def create_tags(self, **kw):
        self.calls.append(("create_tags", kw))
        keys = {t["Key"] for t in kw["Tags"]}
        self.journal.append(f"ec2:create_tags:{','.join(kw['Resources'])}:{','.join(sorted(keys))}")
        if self.create_tags_error and (not self.create_tags_reject_keys
                                       or keys <= self.create_tags_reject_keys):
            raise self.create_tags_error
        # An accepted CreateTags has to be visible to the NEXT describe_instances,
        # for the same reason an accepted terminate has to move the instance: a
        # case that spans two polls would otherwise assert against a world in
        # which nothing the Lambda wrote ever happened. Both LeaseExpires and
        # RunnerSeenAt are written on one poll and read back on a later one.
        for inst in self.instances:
            if inst.get("InstanceId") in kw["Resources"]:
                tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                tags.update({t["Key"]: t["Value"] for t in kw["Tags"]})
                inst["Tags"] = [{"Key": k, "Value": v} for k, v in tags.items()]

    def terminate_instances(self, **kw):
        self.calls.append(("terminate_instances", kw))
        self.journal.append(f"ec2:terminate:{','.join(kw['InstanceIds'])}")
        if self.terminate_error:
            raise self.terminate_error
        # An accepted terminate MOVES the instance. Leaving it 'running' let a case
        # assert an outcome that only held because the fake froze the world: later
        # phases in the same poll see 'shutting-down' in reality, not 'running'.
        changes = []
        for inst in self.instances:
            if inst.get("InstanceId") in kw["InstanceIds"]:
                previous = inst["State"]
                current = previous if previous["Name"] == "terminated" else {"Name": "shutting-down"}
                inst["State"] = current
                changes.append({"InstanceId": inst["InstanceId"], "PreviousState": previous, "CurrentState": current})
        return {"TerminatingInstances": changes}

    def ops(self, name):
        return [kw for op, kw in self.calls if op == name]


class FakeClientError(Exception):
    """Shaped like botocore's ClientError, which carries its code in .response.

    The Lambda cannot import botocore (it is present in the runtime, but the
    handler only ever sees the exception), so it reads the code off the object.
    """

    def __init__(self, code, message="fake"):
        super().__init__(f"An error occurred ({code}): {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


def condition_holds(item, expression, names, values):
    """Evaluate the AND-only condition expressions the Lambdas write.

    Enough of DynamoDB's grammar for those and no more: a term this cannot
    read fails the case rather than passing it.
    """
    if not expression:
        return True
    for term in expression.split(" AND "):
        term = term.strip()
        absent = re.fullmatch(r"attribute_not_exists\(([#\w]+)\)", term)
        if absent:
            if item is not None and names.get(absent.group(1), absent.group(1)) in item:
                return False
            continue
        compare = re.fullmatch(r"([#\w]+) (=|>=) (:\w+)", term)
        assert compare, f"FakeDynamoDB cannot evaluate {term!r}"
        if item is None:
            return False
        have = item.get(names.get(compare.group(1), compare.group(1)))
        want = values[compare.group(3)]
        if not have or set(have) != set(want):
            return False
        (kind, got), = have.items()
        expected = want[kind]
        if kind == "N":
            got, expected = int(got), int(expected)
        if compare.group(2) == "=" and got != expected:
            return False
        if compare.group(2) == ">=" and not got >= expected:
            return False
    return True


class FakeDynamoDB:
    """Registration rows with conditional-create semantics.

    Every accepted write changes `items`, and every read answers from it, so a
    case asserts the row that exists after the poll rather than the calls the
    Lambda made. `put_error` rejects the write without landing it (a throttle,
    a permissions change); `write_then_error` lands it and then raises, which
    is a PutItem whose answer was lost on the wire; `concurrent_item` is a row
    another writer creates in the instant before this PutItem, so the
    conditional create fails the way it does when bootstrap wins the race.
    """

    def __init__(self, items=(), put_error=None, write_then_error=False,
                 concurrent_item=None, get_error=None, update_error=None, before_update=None):
        self.items = {}
        for item in items:
            self.items[item["InstanceArn"]["S"]] = item
        self.put_error = put_error
        self.write_then_error = write_then_error
        self.concurrent_item = concurrent_item
        self.get_error = get_error
        # UpdateItem rejected after its condition passed, and a callable run once
        # before the next UpdateItem is evaluated: another writer getting there
        # first, which is how a claim race is staged.
        self.update_error = update_error
        self.before_update = before_update
        self.calls = []

    def get_item(self, **kw):
        self.calls.append(("get_item", kw))
        assert kw.get("ConsistentRead") is True, kw
        if self.get_error:
            raise self.get_error
        item = self.items.get(kw["Key"]["InstanceArn"]["S"])
        return {"Item": item} if item is not None else {}

    def update_item(self, **kw):
        self.calls.append(("update_item", kw))
        if self.before_update is not None:
            hook, self.before_update = self.before_update, None
            hook(self, kw)
        arn = kw["Key"]["InstanceArn"]["S"]
        item = self.items.get(arn)
        names = kw.get("ExpressionAttributeNames", {})
        values = kw.get("ExpressionAttributeValues", {})
        if not condition_holds(item, kw.get("ConditionExpression"), names, values):
            raise FakeClientError("ConditionalCheckFailedException")
        if self.update_error:
            raise self.update_error
        assert kw["UpdateExpression"].startswith("SET "), kw
        updated = dict(item or {"InstanceArn": {"S": arn}})
        for assignment in kw["UpdateExpression"][len("SET "):].split(","):
            attr, value = (part.strip() for part in assignment.split("="))
            updated[names.get(attr, attr)] = values[value]
        self.items[arn] = updated
        return {}

    def put_item(self, **kw):
        self.calls.append(("put_item", kw))
        arn = kw["Item"]["InstanceArn"]["S"]
        if self.concurrent_item is not None:
            concurrent = self.concurrent_item
            self.concurrent_item = None
            self.items[concurrent["InstanceArn"]["S"]] = concurrent
        if kw.get("ConditionExpression") == "attribute_not_exists(InstanceArn)" and arn in self.items:
            raise FakeClientError("ConditionalCheckFailedException")
        if self.write_then_error:
            self.items[arn] = kw["Item"]
            raise self.put_error or OSError("PutItem outcome unknown")
        if self.put_error:
            raise self.put_error
        self.items[arn] = kw["Item"]
        return {}

    def ops(self, name):
        return [kw for op, kw in self.calls if op == name]


class FakeSSM:
    def __init__(self, pat="ghp_test", journal=None, put_error=None, user_data=None,
                 parameters=(), parameter_tags=None, metadata_error=None,
                 tag_errors=None, delete_errors=None, metadata_pages=None):
        self.pat = pat
        self.journal = journal if journal is not None else []
        self.put_error = put_error
        self.puts = []
        self.deletes = []
        self.parameters = list(parameters)
        self.parameter_tags = parameter_tags or {}
        self.metadata_error = metadata_error
        self.tag_errors = tag_errors or {}
        self.delete_errors = delete_errors or {}
        self.metadata_pages = metadata_pages
        self.metadata_calls = []
        self.tag_calls = []
        self.user_data = user_data if user_data is not None else base64.b64encode(gzip.compress(
            b'#!/bin/bash\nREGISTRATION_TABLE="github-runner-registration"\n'
            b'BOOTSTRAP_PARAM="/github-runner/bootstrap/$INSTANCE_ID"\n'
        )).decode()

    def get_parameter(self, **kw):
        self.journal.append(f"ssm:get_parameter:{kw['Name']}")
        if kw["Name"].endswith("/pat"):
            return {"Parameter": {"Value": self.pat}}
        return {"Parameter": {"Value": self.user_data}}

    def put_parameter(self, **kw):
        self.journal.append(f"ssm:put_parameter:{kw['Name']}")
        self.puts.append(kw)
        if self.put_error:
            raise self.put_error
        return {"Version": 1}

    def delete_parameter(self, **kw):
        self.journal.append(f"ssm:delete_parameter:{kw['Name']}")
        self.deletes.append(kw)
        if kw['Name'] in self.delete_errors:
            raise self.delete_errors[kw['Name']]
        return {}

    def describe_parameters(self, **kw):
        self.journal.append('ssm:describe_parameters')
        self.metadata_calls.append(kw)
        if self.metadata_error:
            raise self.metadata_error
        if self.metadata_pages is not None:
            return self.metadata_pages[min(len(self.metadata_calls) - 1, len(self.metadata_pages) - 1)]
        return {"Parameters": self.parameters}

    def list_tags_for_resource(self, **kw):
        self.journal.append(f"ssm:list_tags:{kw['ResourceId']}")
        self.tag_calls.append(kw)
        if kw['ResourceId'] in self.tag_errors:
            raise self.tag_errors[kw['ResourceId']]
        return {"TagList": [{"Key": k, "Value": v} for k, v in self.parameter_tags.get(kw['ResourceId'], {}).items()]}


class FakeLambdaClient:
    def __init__(self, error=None):
        self.invokes = []
        self.calls = []
        self.error = error

    def invoke(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error
        payload = json.loads(kw["Payload"])
        # Webhook-shaped events carry a body; the reuse function takes the job itself.
        if "body" in payload:
            self.invokes.append(json.loads(payload["body"]))

    def arch_invokes(self):
        """Total runners REQUESTED per architecture.

        The cleanup poll sends one invocation per architecture whose payload
        carries the whole deficit as launch_count (a burst of single-launch
        invocations could overshoot the cap: DescribeInstances is eventually
        consistent, so each invocation can miss the instance the previous one
        just launched). Summing launch_count keeps these assertions about
        demand, and invocations_per_arch() below asserts the one-invoke shape.
        """
        counts = {}
        for payload in self.invokes:
            labels = [x.lower() for x in payload["workflow_job"]["labels"]]
            arch = "x86_64" if "x64" in labels else "arm64"
            counts[arch] = counts.get(arch, 0) + payload.get("launch_count", 1)
        return counts

    def invocations_per_arch(self):
        counts = {}
        for payload in self.invokes:
            labels = [x.lower() for x in payload["workflow_job"]["labels"]]
            arch = "x86_64" if "x64" in labels else "arm64"
            counts[arch] = counts.get(arch, 0) + 1
        return counts


class FakeGitHub:
    """Routes GitHub REST URLs to canned JSON, honouring status and page."""

    def __init__(self, runs=(), jobs=None, runners=(), runners_error=False,
                 delete_error=False, recheck=None, journal=None, runners_total=None,
                 omit_runners_total=False, runner_payloads=None,
                 registration_error=False, registration_payload=None, run_records=None):
        self.runs = list(runs)
        # What GET /actions/runs/{id} answers: {run_id: record, or None to fail}. A run not
        # listed is a push to ejc3/fcvm main, the run the reuse path trusts.
        self.run_records = run_records or {}
        self.jobs = jobs or {}
        self.runners = list(runners)
        # Every /actions/runners call raises: a PAT that lost its scope, a 5xx, a
        # rate limit. get_runners() turns it into an unread roster, so the reaper
        # has no record for any instance - the state a decision must survive.
        self.runners_error = runners_error
        # A deregistration that fails must never stop a termination.
        self.delete_error = delete_error
        # What GET /actions/runners/{id} answers, when that must differ from the
        # list this poll already read: {runner_id: record or None-to-fail}.
        self.recheck = recheck or {}
        # What the roster CLAIMS is registered, when that must differ from what it
        # hands back: a page shorter than total_count is a truncated read, and it
        # is indistinguishable from "that runner is not registered" to anything
        # that does not compare the two.
        self.runners_total = runners_total
        # The response carries no total_count key at all, so completeness
        # cannot be checked against anything.
        self.omit_runners_total = omit_runners_total
        # Exact successive /actions/runners payloads, when pagination itself is
        # the input under test: a roster that changes between two complete
        # reads, or a page boundary that shifts under a concurrent registration.
        # Once exhausted, the last payload keeps answering, so a later phase
        # does not get an unrelated fake failure.
        self.runner_payloads = list(runner_payloads) if runner_payloads is not None else None
        self.runner_payload_index = 0
        self.journal = journal if journal is not None else []
        self.requests = []
        self.deletes = []
        self.registration_error = registration_error
        self.registration_payload = registration_payload

    def _payload(self, req):
        url = getattr(req, "url", req)
        method = getattr(req, "method", None)
        self.requests.append(url)
        self.journal.append(f"github:{method or 'GET'}:{url.split('/repos/ejc3/fcvm')[-1]}")
        if method == "POST" and url.endswith('/actions/runners/registration-token'):
            if self.registration_error:
                raise OSError("GitHub registration refused")
            if self.registration_payload is not None:
                return self.registration_payload
            return {"token": "registration-token", "expires_at": (NOW + timedelta(hours=1)).isoformat()}
        if method == "DELETE":
            self.deletes.append(url)
            if self.delete_error:
                raise OSError("GitHub refused the deregistration")
            # Deregistration REMOVES the runner, and a second DELETE for the same id
            # 404s. Without that, a case could not tell "cleaned one orphan" from
            # "deregistered the same runner twice".
            gone = int(url.rsplit("/", 1)[-1])
            before = len(self.runners)
            self.runners = [r for r in self.runners if r.get("id") != gone]
            if len(self.runners) == before:
                raise OSError("HTTP Error 404: Not Found")
            return {}
        page_match = re.search(r"[?&]page=(\d+)", url)
        per_page_match = re.search(r"per_page=(\d+)", url)
        page = int(page_match.group(1)) if page_match else 1
        per_page = int(per_page_match.group(1)) if per_page_match else 30
        one_runner = re.search(r"/actions/runners/(\d+)$", url)
        if one_runner:
            record = self.recheck.get(int(one_runner.group(1)), "unset")
            if record == "unset":
                record = next((r for r in self.runners
                               if r.get("id") == int(one_runner.group(1))), None)
            if record is None:
                raise OSError("GitHub is unreachable")
            return record
        if "/actions/runners" in url:
            if self.runners_error:
                raise OSError("GitHub is unreachable")
            if self.runner_payloads:
                index = min(self.runner_payload_index, len(self.runner_payloads) - 1)
                self.runner_payload_index += 1
                return self.runner_payloads[index]
            window = self.runners[(page - 1) * per_page: page * per_page]
            if self.omit_runners_total:
                return {"runners": window}
            total = len(self.runners) if self.runners_total is None else self.runners_total
            return {"total_count": total, "runners": window}
        jobs_match = re.search(r"/actions/runs/(\d+)/jobs", url)
        if jobs_match:
            jobs = self.jobs.get(int(jobs_match.group(1)), [])
            window = jobs[(page - 1) * per_page: page * per_page]
            return {"total_count": len(jobs), "jobs": window}
        one_run = re.search(r"/actions/runs/(\d+)$", url)
        if one_run:
            run_id = int(one_run.group(1))
            record = self.run_records.get(run_id, "unset")
            if record == "unset":
                record = trusted_run_record(run_id)
            if record is None:
                raise OSError("GitHub is unreachable")
            return record
        status_match = re.search(r"[?&]status=(\w+)", url)
        if not status_match:
            # Fail LOUDLY: the Lambdas wrap GitHub calls in broad except blocks,
            # so a silently unrouted URL would read as "no demand" and pass.
            raise ValueError(f"FakeGitHub has no route for {url}")
        status = status_match.group(1)
        matched = [r for r in self.runs if r["status"] == status]
        window = matched[(page - 1) * per_page: page * per_page]
        return {"total_count": len(matched), "workflow_runs": window}

    def as_urllib(self):
        github = self

        class Response:
            def __init__(self, data):
                self.data = json.dumps(data).encode()

            def read(self, limit=None):
                return self.data if limit is None else self.data[:limit]

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        # Request objects carry the method so a DELETE (deregistration) is
        # distinguishable from a GET at the point urlopen is actually called.
        class Req:
            def __init__(self, url, method=None):
                self.url = url
                self.method = method

        module = types.SimpleNamespace()
        module.request = types.SimpleNamespace(
            Request=lambda url, **kw: Req(url, kw.get("method")),
            urlopen=lambda req, **kw: Response(github._payload(req)),
        )
        return module


_BASE_ENV = dict(os.environ)



def capture_emf(emit, **kwargs):
    """Run emit_decision and return the EMF dict it printed."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        emit(**kwargs)
    return json.loads(buf.getvalue().strip().splitlines()[-1])


def load_lambda(source, ec2, ssm, lambda_client=None, github=None, env=None, now=NOW,
                dynamodb=None, launch_ec2=None, regions=None):
    """exec the Lambda source with its AWS and GitHub edges replaced.

    os.environ is reset to the process baseline first: exec does not isolate
    imports, so the env vars below land in the REAL environment and would
    otherwise leak between cases (a WEBHOOK_SECRET set by one case must not
    still be set for the next).

    regions, {region: FakeEC2} in RUNNER_REGIONS order, gives each runner region
    its own EC2 (every EC2 client of that region, the launch client included).
    The Lambda reads RUNNER_REGIONS as it loads, so that is set before the exec.
    """
    os.environ.clear()
    os.environ.update(_BASE_ENV)
    if regions:
        os.environ["RUNNER_REGIONS"] = json.dumps(list(regions))
    clients = {"ec2": ec2, "ssm": ssm, "lambda": lambda_client,
               "dynamodb": dynamodb or FakeDynamoDB()}
    fake_boto3 = types.ModuleType("boto3")
    client_options = []
    def client(service, **kw):
        client_options.append((service, kw))
        if service == "ec2" and regions:
            return regions[kw["region_name"]]
        # The webhook's RunInstances client is its one EC2 client built with a
        # config; a case can hand it a separate fake to see which calls use it.
        if service == "ec2" and "config" in kw and launch_ec2 is not None:
            return launch_ec2
        return clients[service]
    fake_boto3.client = client
    sys.modules["boto3"] = fake_boto3
    fake_botocore = types.ModuleType("botocore")
    fake_config = types.ModuleType("botocore.config")
    fake_config.Config = lambda **kw: types.SimpleNamespace(**kw)
    fake_botocore.config = fake_config
    sys.modules["botocore"] = fake_botocore
    sys.modules["botocore.config"] = fake_config

    namespace = {"__name__": "lambda_function"}
    exec(compile(source, "<lambda_function.py>", "exec"), namespace)
    namespace['_test_client_options'] = client_options

    if github is not None:
        namespace["urllib"] = github.as_urllib()
    namespace["os"].environ.update({
        "LAUNCH_SUBNETS": json.dumps(LAUNCH_SUBNETS),
        # Terraform sets both; LAUNCH_SUBNETS must win.
        "SUBNET_ID": SUBNET_A,
        "SECURITY_GROUP_ID": "sg-test",
        "INSTANCE_PROFILE": "runner-profile",
        "USER_DATA_PARAM": "/github-runner/user-data",
        "WEBHOOK_FUNCTION": "github-runner-webhook",
        "REUSE_FUNCTION": "github-runner-reuse",
        "MAX_RUNNERS_ARM64": "4",
        "MAX_RUNNERS_X86_64": "4",
        "REGISTRATION_TABLE": "github-runner-registration",
        "RUNNER_ACCOUNT_ID": ACCOUNT_ID,
        **(env or {}),
    })

    # Freeze the clock so "stalled for 20 minutes" is a fact, not a race.
    #
    # The tz argument is honoured rather than ignored: every Lambda call site
    # passes timezone.utc, and one that stopped would start comparing a naive
    # clock against boto3's aware LaunchTime. A fake that returns an aware value
    # either way hides that, so `now()` with no tz returns naive here exactly as
    # the real datetime does.
    if "datetime" in namespace:
        class FixedDatetime(namespace["datetime"]):
            @classmethod
            def now(cls, tz=None):
                return now if tz is not None else now.replace(tzinfo=None)

        namespace["datetime"] = FixedDatetime
    return namespace


def instance(instance_id, instance_type, state, age_minutes, arch="x86_64", tags=None,
             state_reason=None, az=None):
    """One DescribeInstances record. `az` sets Placement, which EC2 keeps on a
    terminated record after dropping its SubnetId; without it the record's AZ is
    unknown, and the launcher treats a failure on it as a failure in every AZ."""
    all_tags = {"Role": "github-runner", "Name": f"github-runner-{arch}"}
    all_tags.update(tags or {})
    record = {
        "InstanceId": instance_id,
        "InstanceType": instance_type,
        "State": {"Name": state},
        "LaunchTime": NOW - timedelta(minutes=age_minutes),
        "Tags": [{"Key": k, "Value": v} for k, v in all_tags.items()],
    }
    if state_reason:
        record["StateReason"] = {"Code": state_reason}
    if az:
        record["Placement"] = {"AvailabilityZone": az}
    return record


def run(run_id, status):
    return {"id": run_id, "status": status}


def trusted_run_record(run_id, event="push", head_branch="main", head_repository="ejc3/fcvm"):
    return {"id": run_id, "event": event, "head_branch": head_branch,
            "head_repository": {"full_name": head_repository}}


def job(status, arch, name="job"):
    labels = ["self-hosted", "Linux", "X64" if arch == "x86_64" else "ARM64"]
    return {"name": name, "status": status, "labels": labels}


def instance_arn(instance_id):
    return f"arn:aws:ec2:{REGION}:{ACCOUNT_ID}:instance/{instance_id}"


def registration_calls(dynamodb):
    """DynamoDB calls on instance registration rows, without the poll's queue-scan records."""
    return [(op, kw) for op, kw in dynamodb.calls
            if not kw.get("Key", kw.get("Item", {})).get("InstanceArn", {}).get("S", "").startswith("queue-scan#")]


def registration_items(dynamodb):
    """Instance registration rows, without the poll's queue-scan records."""
    return {key: item for key, item in dynamodb.items.items() if not key.startswith("queue-scan#")}


def registered_item(instance_id="i-lease", runner_id=77, runner_name=None):
    """One registration claim as user data writes it."""
    name = runner_name or f"runner-{instance_id}"
    return {
        "InstanceArn": {"S": instance_arn(instance_id)},
        "State": {"S": "registered"},
        "InstanceId": {"S": instance_id},
        "RunnerName": {"S": name},
        "RunnerId": {"N": str(runner_id)},
        "RegisteredAt": {"S": NOW.isoformat()},
    }


def reaping_item(instance_id="i-lease"):
    """One cleanup-owned claim, after which bootstrap can no longer start the service."""
    return {
        "InstanceArn": {"S": instance_arn(instance_id)},
        "State": {"S": "reaping"},
        "InstanceId": {"S": instance_id},
        "ReapingAt": {"S": NOW.isoformat()},
    }


# --------------------------------------------------------------------------
# Cases: the x86 spot fallback
# --------------------------------------------------------------------------

def webhook(ec2, **kw):
    kw.setdefault("github", FakeGitHub())
    return load_lambda(WEBHOOK_SRC, ec2, kw.pop("ssm", FakeSSM()), **kw)


def launched_types(ec2):
    return [kw["InstanceType"] for kw in ec2.ops("run_instances")]


def launched_pools(ec2):
    """(subnet, instance type) of every run_instances attempt, in order."""
    return [(kw["NetworkInterfaces"][0]["SubnetId"], kw["InstanceType"])
            for kw in ec2.ops("run_instances")]


def type_order(arch="x86_64"):
    """The launcher's own list, so these cases follow it instead of pinning it.

    Pinned copies went stale the moment the storeless types were removed.
    """
    return webhook(FakeEC2([]))["get_instance_types"](arch)


def case_aws_capacity_verdict_advances_the_type():
    """AWS's own state reason on a dead instance moves the launcher along in that AZ."""
    head = type_order()[0]
    ec2 = FakeEC2([instance("i-dead", head, "terminated", 60, az="us-west-1c",
                            state_reason="Server.InsufficientInstanceCapacity")])
    webhook(ec2)["launch_runner"]("x86_64")
    assert launched_pools(ec2) == [(SUBNET_C, type_order()[1])], launched_pools(ec2)


def case_stalled_pending_launch_advances_the_type():
    """A launch still pending past the startup window is a capacity failure."""
    head = type_order()[0]
    # A runner in us-west-1a keeps the two AZs level, so the launch starts in us-west-1c.
    ec2 = FakeEC2([instance("i-stuck", head, "pending", 20, az="us-west-1c"),
                   instance("i-live-a", head, "running", 30, az="us-west-1a")])
    webhook(ec2)["launch_runner"]("x86_64")
    assert launched_pools(ec2) == [(SUBNET_C, type_order()[1])], launched_pools(ec2)


def case_a_batch_of_spot_launches_is_spread_across_the_zones():
    """AWS reclaims a spot pool's instances together, so a pool that sits in one AZ is lost
    together: on 2026-11-24 five x86 runners in one AZ went in the same minute. A batch, which
    is how a pool is refilled after a reclaim, alternates between the AZs."""
    head = type_order()[0]
    ec2 = FakeEC2()
    event = {"body": json.dumps({"action": "queued", "workflow_job": {"labels": ["X64"]},
                                 "launch_count": 4})}
    result = webhook(ec2)["handler"](event, None)
    assert "Launched 4 x86_64 runner(s)" in result["body"], result
    assert launched_pools(ec2) == [(SUBNET_C, head), (SUBNET_A, head), (SUBNET_C, head), (SUBNET_A, head)], \
        launched_pools(ec2)


def case_a_spot_launch_starts_in_the_zone_with_the_fewest_live_spot_runners():
    """Live means pending or running. A terminated runner, the other architecture's runners and
    on-demand hosts (which are not reclaimed) do not count."""
    head = type_order()[0]
    fleet = [instance("i-c1", head, "running", 30, az="us-west-1c"),
             instance("i-c2", head, "pending", 2, az="us-west-1c"),
             instance("i-a1", head, "running", 30, az="us-west-1a"),
             instance("i-a-gone", head, "terminated", 30, az="us-west-1a"),
             instance("i-c-od", head, "running", 30, az="us-west-1c", tags={"Market": "on-demand"}),
             instance("i-a-arm", type_order("arm64")[0], "running", 30, arch="arm64", az="us-west-1a")]
    ec2 = FakeEC2(fleet)
    webhook(ec2)["launch_runner"]("x86_64")
    assert launched_pools(ec2) == [(SUBNET_A, head)], launched_pools(ec2)
    # An on-demand launch is not spread: it keeps Terraform's order. The on-demand host sits in
    # us-west-1c, so a spread that counted it would start in us-west-1a instead.
    ec2 = FakeEC2(fleet)
    webhook(ec2)["launch_runner"]("x86_64", market="on-demand")
    assert launched_pools(ec2) == [(SUBNET_C, head)], launched_pools(ec2)


def case_capacity_failed_tag_advances_the_type():
    """The tag the cleanup Lambda stamps survives the instance's termination."""
    head = type_order()[0]
    ec2 = FakeEC2([instance("i-reaped", head, "terminated", 30, az="us-west-1c",
                            tags={"CapacityFailedAt": NOW.isoformat()})])
    webhook(ec2)["launch_runner"]("x86_64")
    assert launched_pools(ec2) == [(SUBNET_C, type_order()[1])], launched_pools(ec2)


def case_pending_inside_the_startup_window_is_not_a_failure():
    """A metal instance that is merely still booting must not rotate the list."""
    head = type_order()[0]
    # A runner in us-west-1a keeps the two AZs level, so the launch starts in us-west-1c.
    ec2 = FakeEC2([instance("i-booting", head, "pending", 5, az="us-west-1c"),
                   instance("i-live-a", head, "running", 30, az="us-west-1a")])
    webhook(ec2)["launch_runner"]("x86_64")
    assert launched_pools(ec2) == [(SUBNET_C, head)], launched_pools(ec2)


def case_every_type_failed_still_launches():
    """Deprioritising must never empty the list, in any AZ."""
    every = type_order()
    dead = [instance(f"i-{t}-{az}", t, "terminated", 10, az=az,
                     state_reason="Server.InsufficientInstanceCapacity")
            for t in every for az in ("us-west-1c", "us-west-1a")]
    ec2 = FakeEC2(dead)
    module = webhook(ec2)
    subnets = module["get_launch_subnets"]()
    failed = module["capacity_failures"](dead, NOW)
    assert len(failed) == len(every) * len(subnets), failed
    order = module["launch_candidates"]("x86_64", subnets, failed)
    assert order == module["launch_candidates"]("x86_64", subnets), order
    module["launch_runner"]("x86_64")
    assert launched_pools(ec2) == [(SUBNET_C, every[0])], launched_pools(ec2)


def case_every_launchable_type_has_instance_storage():
    """A storeless type is unusable to THIS bootstrap, so do not launch one.

    user_data builds /mnt/fcvm-btrfs only from instance-store NVMe. fcvm itself
    does not need instance store (setup falls back to a loopback btrfs image,
    src/setup/storage.rs); what it requires is btrfs, for reflink CoW. So the
    constraint is the bootstrap's, and holds until user_data grows that
    fallback. On 2026-08-15 a c7g.metal spot instance came up, died in
    user_data with no disk to find, never registered, and billed while jobs
    queued -- while c5.metal and c6i.metal sat in the x86 list with the same
    defect.

    AWS marks instance storage with a 'd' in the family (c5d, m5d, c7gd,
    m6id). Confirm any addition for real with:
      aws ec2 describe-instance-types --instance-types <t> \
        --query 'InstanceTypes[].InstanceStorageSupported'
    """
    module = webhook(FakeEC2([]))
    for arch in ("x86_64", "arm64"):
        types = module["get_instance_types"](arch)
        assert types, f"{arch} has no launchable types"
        for t in types:
            family = t.split(".")[0]
            assert family.endswith("d") or "d" in family[2:], (
                f"{arch}: {t} has no instance storage; it would boot a runner "
                f"that cannot build /mnt/fcvm-btrfs"
            )


def case_every_new_runner_declares_the_registration_protocol():
    """Only a launch tagged with the handshake may be reaped through its row."""
    ec2 = FakeEC2()
    webhook(ec2)["launch_runner"]("arm64")
    calls = ec2.ops("run_instances")
    assert len(calls) == 1, calls
    instance_tags = next(spec["Tags"] for spec in calls[0]["TagSpecifications"]
                         if spec["ResourceType"] == "instance")
    tags = {tag["Key"]: tag["Value"] for tag in instance_tags}
    assert tags["RunnerRegistrationProtocol"] == "ddb-v1", tags


def case_every_new_runner_is_excluded_from_inspector_agent_scanning():
    """Inspector's SSM agent installs its scanner with apt about 90 s after boot.

    A runner is a one-job host, and a CI job's apt-get fails on the held lock: on
    2026-09-13 three fcvm jobs lost "Install dependencies" to that install. The
    exclusion tag has to be on the instance from launch, before the agent registers.
    The tag alone only suppresses findings: Inspector still invokes its SSM plugin
    unless the instance's tags are readable through instance metadata.
    """
    for arch in ("arm64", "x86_64"):
        ec2 = FakeEC2()
        webhook(ec2)["launch_runner"](arch)
        calls = ec2.ops("run_instances")
        assert len(calls) == 1, (arch, calls)
        instance_tags = next(spec["Tags"] for spec in calls[0]["TagSpecifications"]
                             if spec["ResourceType"] == "instance")
        tags = {tag["Key"]: tag["Value"] for tag in instance_tags}
        assert "InspectorEc2Exclusion" in tags, (arch, tags)
        assert calls[0]["MetadataOptions"].get("InstanceMetadataTags") == "enabled", (arch, calls[0]["MetadataOptions"])


def case_every_launch_tag_key_is_one_the_launch_policy_allows():
    """RunInstances with a tag key outside TagOnlyDuringRunnerLaunch is denied outright.

    The policy's aws:TagKeys list is ForAllValues, so one unlisted key in any tag
    specification fails every launch, and the fake EC2 here would never notice.
    Instance tags are also served through IMDS, which accepts only keys made of
    letters, digits and + - = . , _ : @.
    """
    source = TF_FILE.read_text()
    policy = re.search(r'^resource "aws_iam_role_policy" "runner_lambda" \{\n.*?^\}',
                       source, re.M | re.S).group()
    launch = next(s for s in re.split(r'\n      \},\n      \{\n', policy)
                  if re.search(r'Sid\s*=\s*"TagOnlyDuringRunnerLaunch"', s))
    allowed = set(re.findall(r'"([^"]+)"', re.search(r'"aws:TagKeys"\s*=\s*\[(.*?)\]', launch).group(1)))
    for arch in ("arm64", "x86_64"):
        for job_id in (None, 987654321):
            ec2 = FakeEC2()
            webhook(ec2)["launch_runner"](arch, job_id=job_id)
            for call in ec2.ops("run_instances"):
                keys = {tag["Key"] for spec in call["TagSpecifications"] for tag in spec["Tags"]}
                inst_tags = {tag["Key"]: tag["Value"] for tag in call["TagSpecifications"][0]["Tags"]}
                assert "RunnerRegistrationProtocol" in keys, (arch, keys)
                assert inst_tags.get("Repo") == "ejc3/fcvm", (arch, inst_tags)
                assert inst_tags.get("JobId") == (str(job_id) if job_id is not None else None), (arch, job_id, inst_tags)
                assert keys <= allowed, (arch, sorted(keys - allowed), sorted(allowed))
                for key in keys:
                    assert re.fullmatch(r"[A-Za-z0-9+\-=.,_:@]+", key), (arch, key)


def case_controller_first_accepts_older_pat_script_without_unused_credential():
    for claims in (False, True):
        script = '#!/bin/bash\n' + ('REGISTRATION_TABLE="table"\n' if claims else '')
        script += 'PAT=$(aws ssm get-parameter --name /github-runner/pat)\n'
        ssm = FakeSSM(user_data=base64.b64encode(gzip.compress(script.encode())).decode())
        ec2 = FakeEC2()
        github = FakeGitHub()
        webhook(ec2, ssm=ssm, github=github)["launch_runner"]("arm64")
        assert not ssm.puts, "old script leaves an unused bootstrap credential"
        assert not any("registration-token" in url for url in github.requests)
        tags = {t["Key"]: t["Value"] for t in ec2.ops("run_instances")[0]["TagSpecifications"][0]["Tags"]}
        assert (tags.get("RunnerRegistrationProtocol") == "ddb-v1") == claims, tags


def case_invalid_or_oversized_user_data_cannot_allocate_runner():
    invalid = ["not-base64!", base64.b64encode(b"not a bash script").decode(),
               base64.b64encode(gzip.compress(b"#!/bin/bash\n" + b"x" * 262144)).decode(),
               base64.b64encode(gzip.compress(b'#!/bin/bash\nBOOTSTRAP_PARAM="/github-runner/bootstrap/$INSTANCE_ID"\n')).decode()]
    for value in invalid:
        ec2 = FakeEC2()
        module = webhook(ec2, ssm=FakeSSM(user_data=value))
        try:
            module["launch_runner"]("arm64")
            raise AssertionError("invalid script was accepted")
        except RuntimeError:
            pass
        assert not ec2.ops("run_instances"), "bad script allocated billable metal"


def case_controller_recognizes_real_terraform_user_data_document():
    source = TF_FILE.read_text()
    script = source.split('runner_user_data = <<-EOF\n', 1)[1].split('\nEOF\n', 1)[0] + '\n'
    wire = base64.b64encode(gzip.compress(script.encode())).decode()
    # IAM cutoff keeps the broker document; it cannot restore a PAT-reading boot.
    assert webhook(FakeEC2())["user_data_protocol"](wire) == (True, True, True)
    assert '/github-runner/pat' not in script
    runner_grants = (TF_FILE.parent / 'runner-vpc.tf').read_text()
    assert 'aws_iam_policy.ssm_managed_instance.arn' in runner_grants
    assert 'DenyReusableParameterPayloads' in runner_grants
    assert 'Resource = aws_ssm_parameter.github_runner_pat[0].arn' not in runner_grants


def case_registration_credential_is_brokered_only_after_instance_exists():
    journal = []
    ec2 = FakeEC2(journal=journal)
    ssm = FakeSSM(journal=journal)
    module = webhook(ec2, ssm=ssm, github=FakeGitHub(journal=journal))
    instance_id, _ = module["launch_runner"]("arm64")
    mint = journal.index("github:POST:/actions/runners/registration-token")
    launch = next(i for i, value in enumerate(journal) if value.startswith("ec2:run_instances:"))
    put = journal.index(f"ssm:put_parameter:/github-runner/bootstrap/{instance_id}")
    assert mint < launch < put, journal
    credential = ssm.puts[0]
    assert credential["Type"] == "SecureString" and credential["Overwrite"] is False, credential
    tags = {t["Key"]: t["Value"] for t in credential["Tags"]}
    assert tags["InstanceArn"] == f"arn:aws:ec2:{REGION}:{ACCOUNT_ID}:instance/{instance_id}", tags
    assert tags["CredentialExpiresAt"] == (NOW + timedelta(hours=1)).isoformat(), tags
    assert "registration-token" not in json.dumps(ec2.ops("run_instances")), "credential leaked into EC2"
    assert "ghp_test" not in json.dumps(ec2.ops("run_instances")), "PAT leaked into EC2"


def termination_events(output):
    events = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    return [event for event in events if event.get("event") == "runner_termination_accepted"]


def case_broker_failure_never_falls_through_to_another_launch():
    class TrackedLaunch(FakeEC2):
        def run_instances(self, **kw):
            response = super().run_instances(**kw)
            instance_id = response["Instances"][0]["InstanceId"]
            self.instances.append(instance(instance_id, kw["InstanceType"], "pending", 0, arch="arm64"))
            return response

    ec2 = TrackedLaunch()
    ssm = FakeSSM(put_error=OSError("do-not-print-this-secret"))
    module = webhook(ec2, ssm=ssm)
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        try:
            module["launch_runner"]("arm64")
        except module["RunnerBootstrapError"]:
            pass
        else:
            raise AssertionError("postlaunch broker failure was accepted")
    assert len(ec2.ops("run_instances")) == 1, ec2.calls
    assert len(ec2.ops("terminate_instances")) == 1, ec2.calls
    assert len(ssm.deletes) == 1, ssm.deletes
    assert termination_events(output.getvalue()) == [{
        "event": "runner_termination_accepted", "instance_id": ec2.instances[0]["InstanceId"],
        "region": REGION, "reason": "bootstrap-failure",
    }]
    assert "do-not-print-this-secret" not in output.getvalue(), output.getvalue()


def case_unusable_registration_token_refuses_before_allocating_metal():
    for github in (
        FakeGitHub(registration_error=True),
        FakeGitHub(registration_payload={"token": "expired", "expires_at": NOW.isoformat()}),
        FakeGitHub(registration_payload={"token": None}),
        FakeGitHub(registration_payload={"token": "too-long-lived", "expires_at": (NOW + timedelta(hours=2)).isoformat()}),
        FakeGitHub(registration_payload={"token": "no-timezone", "expires_at": (NOW + timedelta(hours=1)).replace(tzinfo=None).isoformat()}),
        FakeGitHub(registration_payload={"token": "x" * 4097, "expires_at": (NOW + timedelta(hours=1)).isoformat()}),
        FakeGitHub(registration_payload={"token": "x" * 16385}),
        FakeGitHub(registration_payload=[]),
    ):
        ec2 = FakeEC2()
        module = webhook(ec2, github=github)
        try:
            module["launch_runner"]("arm64")
        except (RuntimeError, OSError):
            pass
        else:
            raise AssertionError("unusable token was accepted")
        assert not ec2.ops("run_instances"), ec2.calls


def case_broker_failure_is_handled_without_async_launch_retry():
    ec2 = FakeEC2()
    module = webhook(ec2, ssm=FakeSSM(put_error=OSError("SSM refused")))
    event = {"body": json.dumps({"action": "queued", "workflow_job": {"labels": ["ARM64"]}, "launch_count": 4})}
    result = module["handler"](event, None)
    assert result["statusCode"] == 503, result
    assert len(ec2.ops("run_instances")) == 1, ec2.calls


def case_partial_batch_broker_failure_preserves_prior_successful_launch():
    class UniqueEC2(FakeEC2):
        def run_instances(self, **kw):
            super().run_instances(**kw)
            return {'Instances': [{'InstanceId': f'i-{len(self.ops("run_instances")):017x}'}]}

    class FailSecondPublication(FakeSSM):
        def put_parameter(self, **kw):
            result = super().put_parameter(**kw)
            if len(self.puts) == 2:
                raise OSError('second publication answer lost')
            return result

    ec2, ssm = UniqueEC2(), FailSecondPublication()
    module = webhook(ec2, ssm=ssm)
    event = {'body': json.dumps({'action': 'queued',
                                'workflow_job': {'labels': ['ARM64']}, 'launch_count': 4})}
    result = module['handler'](event, None)
    assert result['statusCode'] == 503, result
    assert len(ec2.ops('run_instances')) == 2, ec2.calls
    assert ec2.ops('terminate_instances') == [{'InstanceIds': ['i-00000000000000002']}], ec2.calls
    assert ssm.deletes == [{'Name': '/github-runner/bootstrap/i-00000000000000002'}], ssm.deletes
    assert len(ssm.puts) == 2, ssm.puts


def case_new_runners_are_encrypted_imdsv2_and_shutdown_terminates():
    ec2 = FakeEC2()
    webhook(ec2)["launch_runner"]("arm64")
    launch = ec2.ops("run_instances")[0]
    assert launch["BlockDeviceMappings"][0]["Ebs"]["Encrypted"] is True, launch
    assert launch["MetadataOptions"]["HttpTokens"] == "required", launch
    assert launch["InstanceInitiatedShutdownBehavior"] == "terminate", launch
    tags = {s["ResourceType"]: {t["Key"]: t["Value"] for t in s["Tags"]} for s in launch["TagSpecifications"]}
    for kind in ("instance", "volume", "network-interface"):
        assert tags[kind]["Role"] == "github-runner", tags


def case_controller_passrole_is_pinned_to_runner_role_and_ec2():
    """Guard the actual Terraform policy and every runtime architecture profile.

    This is a source regression guard, not a substitute for post-plan AWS IAM
    simulation against the complete rendered policy and current attachments.
    """
    source = TF_FILE.read_text()
    policy = re.search(r'^resource "aws_iam_role_policy" "runner_lambda" \{\n.*?^\}',
                       source, re.M | re.S).group()
    statements = re.split(r'\n      \},\n      \{\n', policy)
    passing = [statement for statement in statements if '"iam:PassRole"' in statement]
    assert len(passing) == 3, passing
    by_sid = {re.search(r'Sid\s*=\s*"([^"]+)"', statement).group(1): statement
              for statement in passing}
    allow = by_sid['PassRunnerRoleToEC2Only']
    assert re.search(r'Effect\s*=\s*"Allow"', allow), allow
    assert re.search(r'Action\s*=\s*"iam:PassRole"', allow), allow
    assert re.search(r'Resource\s*=\s*aws_iam_role\.runner\[0\]\.arn\s*\n', allow), allow
    assert re.search(r'StringEquals\s*=\s*\{ "iam:PassedToService" = "ec2.amazonaws.com" \}', allow), allow
    deny_roles = by_sid['DenyPassingOtherRoles']
    assert re.search(r'Effect\s*=\s*"Deny"', deny_roles), deny_roles
    assert re.search(r'NotResource\s*=\s*aws_iam_role\.runner\[0\]\.arn\s*$', deny_roles), deny_roles
    assert 'Condition' not in deny_roles, deny_roles
    deny_service = by_sid['DenyPassingRunnerRoleOutsideEC2']
    assert re.search(r'Effect\s*=\s*"Deny"', deny_service), deny_service
    assert re.search(r'Resource\s*=\s*aws_iam_role\.runner\[0\]\.arn\s*\n', deny_service), deny_service
    assert re.search(r'StringNotEqualsIfExists\s*=\s*\{ "iam:PassedToService" = "ec2.amazonaws.com" \}', deny_service), deny_service
    assert re.search(r'INSTANCE_PROFILE\s*=\s*aws_iam_instance_profile\.runner\[0\]\.name', source)
    profile_source = (TF_FILE.parent / 'runner-vpc.tf').read_text()
    profile = re.search(r'^resource "aws_iam_instance_profile" "runner" \{\n.*?^\}',
                        profile_source, re.M | re.S).group()
    assert re.search(r'role\s*=\s*aws_iam_role\.runner\[0\]\.name', profile), profile
    for arch in ('arm64', 'x86_64'):
        ec2 = FakeEC2()
        webhook(ec2, env={'INSTANCE_PROFILE': 'github-runner-profile'})['launch_runner'](arch)
        for call in ec2.ops('run_instances'):
            assert call['IamInstanceProfile'] == {'Name': 'github-runner-profile'}, call


def case_controller_bootstrap_deletion_uses_supported_global_resource_tag():
    source = (TF_FILE.parent / 'runner-bootstrap.tf').read_text()
    controller = re.search(r'^resource "aws_iam_role_policy" "runner_bootstrap_controller" \{\n.*?^\}',
                           source, re.M | re.S).group()
    statements = re.split(r'\n      \},\n      \{\n', controller)
    deletion = next(s for s in statements if '"DeleteControllerBootstrapCredentialOnly"' in s)
    assert re.search(r'Effect\s*=\s*"Allow"', deletion), deletion
    assert re.search(r'Action\s*=\s*"ssm:DeleteParameter"', deletion), deletion
    assert 'parameter/github-runner/bootstrap/*' in deletion, deletion
    assert re.search(r'StringEquals\s*=\s*\{ "aws:ResourceTag/Role" = "github-runner" \}', deletion), deletion
    assert 'ssm:resourceTag/' not in controller, controller
    assert '"ssm:GetParameter"' not in controller, controller


def case_arm_types_are_graviton3_or_newer():
    """Graviton2 cannot run the nested-virtualisation tests.

    fcvm's test_kvm cases need FEAT_NV2, which arrived with Graviton3. On
    2026-08-15 c6gd.metal and m6gd.metal were added to the ARM list for spot
    availability -- both have instance storage, so the storage check passed --
    and the next job to land on a c6gd.metal turned main red with 9 failures
    (nested KVM, NFS, reflink, copy_file_range). Having a local disk is
    necessary, not sufficient.

    The family digit is the generation: c6gd -> 6 (Graviton2),
    c7gd -> 7 (Graviton3), r8gd -> 8 (Graviton4).
    """
    module = webhook(FakeEC2([]))
    for t in module["get_instance_types"]("arm64"):
        family = t.split(".")[0]
        digits = re.findall(r"\d+", family)
        assert digits, f"cannot read a generation out of {t}"
        assert int(digits[0]) >= 7, (
            f"{t} is Graviton{int(digits[0]) - 4} class (family digit "
            f"{digits[0]}); nested virtualisation needs FEAT_NV2, so ARM "
            f"runners must be Graviton3+ (family digit >= 7)"
        )


def case_synchronous_exception_still_falls_through():
    """The original exception path still advances when AWS does raise."""
    ec2 = FakeEC2(run_instances_errors={type_order()[0]: "InsufficientInstanceCapacity"})
    webhook(ec2)["launch_runner"]("x86_64")
    assert launched_types(ec2) == type_order()[:2], launched_types(ec2)


def case_incident_replay_three_dead_c5d_launches():
    """2026-08-07: three c5d.metal launches at 18:41, 18:46 and 18:51.

    All three returned an instance ID, none reached `running`, and AWS did not
    report instance-terminated-no-capacity until 20:31. The old loop saw no
    exception, so every retry picked c5d.metal again and the rest of the list
    was never tried.

    c5d.metal was the head of the x86 list then. The husks here take whatever
    heads it now, because being the head is what the replay is about. They
    carry no Placement, which the launcher matches to every AZ.
    """
    head = type_order()[0]
    ec2 = FakeEC2([
        instance("i-001e64c56eb71053b", head, "pending", 79),
        instance("i-012093644a97c1b37", head, "pending", 74),
        instance("i-00ead8c13e0bfffff", head, "pending", 69),
    ])
    # GitHub is reachable and has no runner registered for any husk -- required:
    # without a GitHub view, get_capacity deliberately degrades to the instance
    # count and husks WOULD hold slots (fail toward over-counting).
    module = webhook(ec2, github=FakeGitHub())
    module["launch_runner"]("x86_64")
    assert launched_types(ec2) == [type_order()[1]], launched_types(ec2)
    # And the husks are not counted as runners, so the pool is not "full":
    # stalled pending instances are past BOOT_GRACE_MINUTES and not online.
    assert module["get_capacity"]("x86_64")["counted"] == 0


def case_handler_launches_next_type_when_the_pool_is_all_husks():
    """End to end through the webhook entry point, not just launch_runner.

    Four x86 instances exist, so the old count reported the pool full and returned
    "Max x86_64 runners (4) reached". All four are dead launches, so the pool is
    really empty and the next instance type is the one to try.
    """
    head = type_order()[0]
    ec2 = FakeEC2([
        instance("i-001e64c56eb71053b", head, "pending", 79),
        instance("i-012093644a97c1b37", head, "pending", 74),
        instance("i-00ead8c13e0bfffff", head, "pending", 69),
        instance("i-0fb9768c36e56129d", head, "pending", 60),
    ])
    event = {"body": json.dumps({
        "action": "queued",
        "workflow_job": {"labels": ["self-hosted", "Linux", "X64"]},
    })}
    # GitHub reachable, nothing registered: see the husk-counting note above.
    result = webhook(ec2, github=FakeGitHub())["handler"](event, None)
    assert f"Launched 1 x86_64 runner(s) ({type_order()[1]})" in result["body"], result
    assert launched_types(ec2) == [type_order()[1]], launched_types(ec2)


def case_handler_still_refuses_when_the_pool_is_genuinely_full():
    """The cap must still hold for runners that can actually take a job."""
    ec2 = FakeEC2([instance(f"i-live{n}", "c5d.metal", "running", 20) for n in range(4)])
    event = {"body": json.dumps({
        "action": "queued",
        "workflow_job": {"labels": ["self-hosted", "Linux", "X64"]},
    })}
    github = FakeGitHub(runners=[
        {"id": n + 1, "name": f"runner-i-live{n}", "status": "online", "busy": False}
        for n in range(4)
    ])
    result = webhook(ec2, github=github)["handler"](event, None)
    assert result["body"] == "Max x86_64 runners (4) reached", result
    assert launched_types(ec2) == [], launched_types(ec2)


def case_ordinary_spot_reclaim_does_not_rotate():
    """A reclaimed runner is not a failed launch.

    Server.SpotInstanceTermination covers a runner that worked for an hour and was
    taken back, so it must not push the working type to the back of the list.
    """
    ec2 = FakeEC2([instance("i-reclaimed", "c7gd.metal", "terminated", 90, arch="arm64",
                            state_reason="Server.SpotInstanceTermination")])
    webhook(ec2)["launch_runner"]("arm64")
    assert launched_types(ec2) == ["c7gd.metal"], launched_types(ec2)


def case_starved_fires_when_wedged_runners_hold_the_cap():
    """The 2026-08-07 shape: the pool is FULL of runners that cannot take work.

    Both wedged ARM runners were GitHub-online for the whole 3.5-hour window, so
    `counted` was 4 of 4 and the original `counted < max_runners` gate held
    ScaleUpStarved at 0 for exactly the incident it was written for. Queued work plus
    a refusal is the signal; whether the cap is full is not.
    """
    emit = webhook(FakeEC2([]))["emit_decision"]
    line = capture_emf(emit, arch="arm64", queued_jobs=3,
                       capacity={"counted": 4, "instances": 4, "online": 4,
                                 "booting": 0, "degraded": False},
                       max_runners=4, decision="blocked", detail="cap reached")
    assert line["ScaleUpStarved"] == 1, line
    assert line["OnlineRunners"] == 4, line
    # Runners exist and answer GitHub; they just cannot drain the queue.
    assert line["ZeroOnlineRunners"] == 0, line


def case_starved_is_quiet_when_nothing_is_queued():
    """A refusal with no queued work is just the cap doing its job."""
    emit = webhook(FakeEC2([]))["emit_decision"]
    line = capture_emf(emit, arch="arm64", queued_jobs=0,
                       capacity={"counted": 4, "instances": 4, "online": 4,
                                 "booting": 0, "degraded": False},
                       max_runners=4, decision="blocked", detail="cap reached")
    assert line["ScaleUpStarved"] == 0, line


def case_zero_online_fires_when_the_pool_is_empty():
    """Queued work, nothing online, and nothing on the way either.

    `booting: 0` is the point. An earlier version of this case used booting: 4, which
    is a cold start rather than an outage -- it asserted the very false positive the
    boot-grace suppression exists to prevent, and only passed because the bug was there.
    """
    emit = webhook(FakeEC2([]))["emit_decision"]
    line = capture_emf(emit, arch="x86_64", queued_jobs=2,
                       capacity={"counted": 0, "instances": 0, "online": 0,
                                 "booting": 0, "degraded": False},
                       max_runners=4, decision="blocked", detail="all husks reaped")
    assert line["ZeroOnlineRunners"] == 1, line
    assert line["OnlineRunners"] == 0, line


def case_zero_online_is_quiet_during_a_cold_start():
    """A normal cold start has online == 0 while metal boots -- that is not an outage.

    BOOT_GRACE_MINUTES allows 15 minutes for registration, so keying on `online` alone
    would raise this on the poll after every cold start and page in ten minutes while
    the capacity that was just requested was arriving exactly as intended.
    """
    emit = webhook(FakeEC2([]))["emit_decision"]
    line = capture_emf(emit, arch="arm64", queued_jobs=2,
                       capacity={"counted": 2, "instances": 2, "online": 0,
                                 "booting": 2, "degraded": False},
                       max_runners=4, decision="launched", detail="cold start")
    assert line["ZeroOnlineRunners"] == 0, line


def case_zero_online_is_suppressed_while_degraded():
    """With GitHub unreachable `online` is 0 by construction -- pure noise."""
    emit = webhook(FakeEC2([]))["emit_decision"]
    line = capture_emf(emit, arch="x86_64", queued_jobs=2,
                       capacity={"counted": 4, "instances": 4, "online": 0,
                                 "booting": 0, "degraded": True},
                       max_runners=4, decision="blocked", detail="github unreachable")
    assert line["ZeroOnlineRunners"] == 0, line


def case_arm_is_unaffected():
    ec2 = FakeEC2([instance("i-ok", "c7gd.metal", "running", 30, arch="arm64")])
    webhook(ec2)["launch_runner"]("arm64")
    assert launched_types(ec2) == ["c7gd.metal"], launched_types(ec2)


def case_one_arch_failure_does_not_rotate_the_other():
    """x86 instances must not deprioritise an ARM type, or vice versa."""
    ec2 = FakeEC2([instance("i-x", "c5d.metal", "pending", 40, arch="x86_64")])
    webhook(ec2)["launch_runner"]("arm64")
    assert launched_types(ec2) == ["c7gd.metal"], launched_types(ec2)


# --------------------------------------------------------------------------
# Cases: two runner subnets, us-west-1c tried first
# --------------------------------------------------------------------------

def case_x86_order_leads_with_r5d_and_arm_order_is_unchanged():
    """r5d.metal: c5d.metal's CPU generation, 96 vCPUs and 4x900GB NVMe, 4x the RAM,
    and a spot price 17-20% lower in both runner AZs on 2026-09-13."""
    module = webhook(FakeEC2([]))
    x86, arm = module["get_instance_types"]("x86_64"), module["get_instance_types"]("arm64")
    assert x86 == ["r5d.metal", "c5d.metal", "m5d.metal", "m6id.metal"], x86
    assert arm == ["c7gd.metal", "m7gd.metal", "r7gd.metal"], arm


def case_every_type_is_tried_in_us_west_1c_before_us_west_1a():
    for arch in ("arm64", "x86_64"):
        module = webhook(FakeEC2([]))
        types = module["get_instance_types"](arch)
        order = module["launch_candidates"](arch, module["get_launch_subnets"]())
        assert order == ([(SUBNET_C, "us-west-1c", t) for t in types]
                         + [(SUBNET_A, "us-west-1a", t) for t in types]), order
        ec2 = FakeEC2([])
        webhook(ec2)["launch_runner"](arch)
        assert launched_pools(ec2) == [(SUBNET_C, types[0])], (arch, launched_pools(ec2))


def case_terraform_hands_the_launcher_us_west_1c_first():
    """The order the Lambda walks is Terraform's, so check it at the source."""
    vpc = (TF_FILE.parent / "runner-vpc.tf").read_text()
    # The us-west-1 network inside the region map keeps the 1c-then-1a order the launcher walks.
    refs = re.search(r'"us-west-1" = \{ subnets = concat\(([^)]*)\), security_group', vpc).group(1)
    zones = []
    for ref in refs.split(","):
        name = ref.strip().split(".", 1)[1]
        body = re.search(r'^resource "aws_subnet" "' + re.escape(name) + r'" \{\n.*?^\}',
                         vpc, re.M | re.S).group()
        zones.append(re.search(r'\n  availability_zone\s*=\s*"([^"]+)"', body).group(1))
    assert zones == ["us-west-1c", "us-west-1a"], zones
    source = TF_FILE.read_text()
    assert re.search(r"\n      LAUNCH_SUBNETS\s*=\s*jsonencode\(\[for subnet in local\.runner_fcvm_launch_subnets : "
                     r"\{ subnet_id = subnet\.id, availability_zone = subnet\.availability_zone \}\]\)\n",
                     source), "LAUNCH_SUBNETS is not rendered from the PRIMARY region's subnets"
    # Ohio first, us-west-1 its fallback: never an arbitrary region, never the expensive one first.
    assert re.search(r'\n  runner_regions\s*=\s*\["us-east-2", "us-west-1"\]\n', vpc), \
        "runner_regions is not Ohio first with us-west-1 as its fallback"
    assert re.search(r"\n  runner_fcvm_launch_subnets\s*=\s*var\.enable_github_runner \? local\.runner_networks\[local\.runner_primary_region\]\.subnets", vpc)
    # Kept for the previous controller code during the apply; the first launch subnet, 1c today.
    assert re.search(r"\n      SUBNET_ID\s*=\s*local\.runner_fcvm_launch_subnets\[0\]\.id\n", source), \
        "SUBNET_ID is not the primary region's first launch subnet"


def case_capacity_exhausted_in_us_west_1c_falls_through_to_us_west_1a():
    """The motivating case: ARM spot refused in one AZ is not refused in the other."""
    types = type_order("arm64")
    ec2 = FakeEC2(run_instances_errors={(SUBNET_C, t): "InsufficientInstanceCapacity" for t in types})
    _, instance_type = webhook(ec2)["launch_runner"]("arm64")
    assert launched_pools(ec2) == [(SUBNET_C, t) for t in types] + [(SUBNET_A, types[0])], \
        launched_pools(ec2)
    assert instance_type == types[0], instance_type


def case_capacity_backoff_is_per_type_and_az():
    """A c7gd.metal failure in us-west-1a must not hold c7gd.metal back in us-west-1c.

    Keyed by type alone, the cheapest ARM pool would be skipped every time the
    exhausted AZ had just refused the same type.
    """
    head, second = type_order("arm64")[:2]
    failed_in_a = instance("i-dead-a", head, "terminated", 30, arch="arm64", az="us-west-1a",
                           state_reason="Server.InsufficientInstanceCapacity")
    ec2 = FakeEC2([failed_in_a])
    module = webhook(ec2)
    module["launch_runner"]("arm64")
    assert launched_pools(ec2) == [(SUBNET_C, head)], launched_pools(ec2)
    order = module["launch_candidates"]("arm64", module["get_launch_subnets"](),
                                        module["capacity_failures"]([failed_in_a], NOW))
    assert order[0] == (SUBNET_C, "us-west-1c", head), order
    assert order[-1] == (SUBNET_A, "us-west-1a", head), order

    # The same failure in us-west-1c moves that AZ on to the next type instead. A runner in
    # us-west-1a keeps the two AZs level, so the launch still starts in us-west-1c.
    ec2 = FakeEC2([instance("i-stuck-c", head, "pending", 20, arch="arm64", az="us-west-1c"),
                   instance("i-live-a", head, "running", 30, arch="arm64", az="us-west-1a")])
    webhook(ec2)["launch_runner"]("arm64")
    assert launched_pools(ec2) == [(SUBNET_C, second)], launched_pools(ec2)


def case_a_refused_pool_is_not_retried_within_one_batch():
    """A refusal raised by run_instances leaves no instance record, so the batch remembers it."""
    head, second = type_order("arm64")[:2]
    ec2 = FakeEC2(run_instances_errors={(SUBNET_C, head): "InsufficientInstanceCapacity"})
    event = {"body": json.dumps({"action": "queued", "workflow_job": {"labels": ["ARM64"]},
                                 "launch_count": 3})}
    result = webhook(ec2)["handler"](event, None)
    assert "Launched 3 arm64 runner(s)" in result["body"], result
    # The second launch starts in the other AZ (the first one holds a runner now). The third
    # finds the AZs level and starts in us-west-1c again, where it must skip the pool that
    # refused instead of asking it a second time.
    assert launched_pools(ec2) == [(SUBNET_C, head), (SUBNET_C, second), (SUBNET_A, head), (SUBNET_C, second)], \
        launched_pools(ec2)


def case_single_subnet_environment_still_launches():
    """SUBNET_ID from the previous controller's environment: one subnet, AZ unknown."""
    head, second = type_order()[:2]
    ec2 = FakeEC2([instance("i-dead", head, "terminated", 30, az="us-west-1a",
                            state_reason="Server.InsufficientInstanceCapacity")])
    webhook(ec2, env={"LAUNCH_SUBNETS": "", "SUBNET_ID": "subnet-legacy"})["launch_runner"]("x86_64")
    # An unknown subnet AZ matches every failure record: the old per-type backoff.
    assert launched_pools(ec2) == [("subnet-legacy", second)], launched_pools(ec2)


def case_unusable_launch_subnets_refuse_before_allocating_metal():
    for value in ("not json", "null", "[]", "{}", '{"subnet_id": "subnet-x"}', '["subnet-x"]',
                  '[{"subnet_id": "subnet-x"}]',
                  '[{"subnet_id": "", "availability_zone": "us-west-1c"}]',
                  '[{"subnet_id": 7, "availability_zone": "us-west-1c"}]'):
        ec2 = FakeEC2()
        github = FakeGitHub()
        module = webhook(ec2, github=github, env={"LAUNCH_SUBNETS": value})
        try:
            module["launch_runner"]("arm64")
        except RuntimeError:
            pass
        else:
            raise AssertionError(f"LAUNCH_SUBNETS={value!r} was accepted")
        assert not ec2.ops("run_instances"), (value, ec2.calls)
        assert not any("registration-token" in url for url in github.requests), value


# --------------------------------------------------------------------------
# Cases: every pool of the primary region, then the next listed region
# --------------------------------------------------------------------------

OHIO_A, OHIO_B = "subnet-use2a", "subnet-use2b"
# LAUNCH_NETWORKS as Terraform renders it from runner_regions = ["us-east-2", "us-west-1"].
LAUNCH_NETWORKS = [
    {"region": "us-east-2", "security_group_id": "sg-ohio",
     "subnets": [{"subnet_id": OHIO_A, "availability_zone": "us-east-2a"},
                 {"subnet_id": OHIO_B, "availability_zone": "us-east-2b"}]},
    {"region": "us-west-1", "security_group_id": "sg-west", "subnets": LAUNCH_SUBNETS},
]


def two_regions(ohio_errors=None, west_errors=None):
    """One fake EC2 per runner region, primary first, each with its own runner AMI."""
    regions = {"us-east-2": FakeEC2(run_instances_errors=ohio_errors),
               "us-west-1": FakeEC2(run_instances_errors=west_errors)}
    regions["us-east-2"].runner_ami, regions["us-west-1"].runner_ami = "ami-ohio", "ami-west"
    return regions


def region_webhook(regions, **kw):
    env = {"LAUNCH_NETWORKS": json.dumps(LAUNCH_NETWORKS), **kw.pop("env", {})}
    kw.setdefault("github", FakeGitHub())
    return load_lambda(WEBHOOK_SRC, regions["us-east-2"], kw.pop("ssm", FakeSSM()), regions=regions, env=env, **kw)


def refusing(subnets, arch="arm64", error="InsufficientInstanceCapacity"):
    """run_instances_errors refusing every type of arch in every one of subnets."""
    return {(subnet, instance_type): error for subnet in subnets for instance_type in type_order(arch)}


def case_every_pool_of_the_primary_region_is_tried_before_the_next_region():
    """Ohio out of ARM metal spot is not CI waiting: the launch goes on to us-west-1,
    with us-west-1's own AMI and security group, and the host belongs to us-west-1."""
    types = type_order("arm64")
    regions = two_regions(ohio_errors=refusing([OHIO_A, OHIO_B]))
    ssm = FakeSSM()
    module = region_webhook(regions, ssm=ssm)
    instance_id, instance_type = module["launch_runner"]("arm64")
    ohio, west = regions["us-east-2"], regions["us-west-1"]
    assert launched_pools(ohio) == [(OHIO_A, t) for t in types] + [(OHIO_B, t) for t in types], launched_pools(ohio)
    assert launched_pools(west) == [(SUBNET_C, types[0])], launched_pools(west)
    assert instance_type == types[0], instance_type
    for fake, ami, group in ((ohio, "ami-ohio", "sg-ohio"), (west, "ami-west", "sg-west")):
        for call in fake.ops("run_instances"):
            assert call["ImageId"] == ami and call["NetworkInterfaces"][0]["Groups"] == [group], call
    # Its credential names the instance ARN of its own region, and the facade writes to it there.
    assert module["ec2"].region_of(instance_id) == "us-west-1"
    (put,) = ssm.puts
    tags = {t["Key"]: t["Value"] for t in put["Tags"]}
    assert tags["InstanceArn"] == f"arn:aws:ec2:us-west-1:{ACCOUNT_ID}:instance/{instance_id}", tags


def case_a_launch_the_primary_region_takes_makes_no_launch_call_in_the_next_region():
    """The next region's AMI is looked up only when the walk reaches it, so a launch Ohio
    takes makes no AMI lookup or RunInstances call in us-west-1."""
    regions = two_regions()
    module = region_webhook(regions)
    instance_id, _ = module["launch_runner"]("x86_64")
    assert launched_pools(regions["us-east-2"]) == [(OHIO_A, type_order()[0])], launched_pools(regions["us-east-2"])
    assert regions["us-east-2"].ops("run_instances")[0]["ImageId"] == "ami-ohio"
    # Only the fleet read fans out to every listed region, as it always has.
    assert {op for op, _ in regions["us-west-1"].calls} == {"describe_instances"}, regions["us-west-1"].calls
    assert module["ec2"].region_of(instance_id) == "us-east-2"


def case_a_failed_read_in_the_fallback_region_fails_the_launch_closed():
    """Counting reads every listed region. A host in a region it cannot read may be one more
    over the cap, so a failed read there fails the launch rather than launching blind."""
    regions = two_regions()
    regions["us-west-1"].describe_instances = lambda **kw: (_ for _ in ()).throw(FakeClientError("RequestLimitExceeded"))
    event = {"body": json.dumps({"action": "queued", "workflow_job": {"labels": ["ARM64"]}})}
    try:
        region_webhook(regions)["handler"](event, None)
    except FakeClientError as e:
        assert e.response["Error"]["Code"] == "RequestLimitExceeded", e
    else:
        raise AssertionError("launched with us-west-1 unreadable")
    assert not any(fake.ops("run_instances") for fake in regions.values())


def case_the_refusal_memory_needs_no_new_grant_and_no_runner_can_write_it():
    """The webhook's existing table grant covers the refused-pools# row; a runner's own grant
    reaches only the row keyed by its instance ARN."""
    source = TF_FILE.read_text()
    policy = re.search(r'resource "aws_iam_role_policy" "runner_lambda" \{.*?\n\}\n', source, re.S).group()
    table = policy[policy.index('"dynamodb:GetItem"'):].split("\n      }", 1)[0]
    assert '"dynamodb:UpdateItem"' in table and "aws_dynamodb_table.runner_registration[0].arn" in table, table
    boot = (TF_FILE.parent / "runner-bootstrap.tf").read_text()
    assert '"dynamodb:LeadingKeys" = ["$${ec2:SourceInstanceARN}"]' in boot
    assert "f'refused-pools#{arch}#{market}'" in WEBHOOK_SRC


def case_a_region_without_a_runner_ami_is_skipped_not_the_launch():
    head = type_order("arm64")[0]
    for broken in ("no image", "lookup error"):
        regions = two_regions()
        if broken == "no image":
            regions["us-east-2"].runner_ami = None
        else:
            regions["us-east-2"].runner_ami_error = FakeClientError("RequestLimitExceeded")
        region_webhook(regions)["launch_runner"]("arm64")
        assert regions["us-east-2"].ops("run_instances") == [], broken
        assert launched_pools(regions["us-west-1"]) == [(SUBNET_C, head)], (broken, launched_pools(regions["us-west-1"]))
        assert regions["us-west-1"].ops("run_instances")[0]["ImageId"] == "ami-west", broken
    # With an AMI in no region, nothing is read, minted or launched.
    regions = two_regions()
    regions["us-east-2"].runner_ami = regions["us-west-1"].runner_ami = None
    github, ssm = FakeGitHub(), FakeSSM()
    try:
        region_webhook(regions, github=github, ssm=ssm)["launch_runner"]("arm64")
    except Exception as e:
        assert "No runner AMI found for architecture: arm64" in str(e), e
    else:
        raise AssertionError("launched with no runner AMI in any region")
    assert not any("registration-token" in url for url in github.requests), github.requests
    assert not any("user-data" in entry for entry in ssm.journal), ssm.journal
    assert not any(fake.ops("run_instances") for fake in regions.values())


def case_on_demand_leaves_a_region_only_on_a_capacity_or_quota_refusal():
    """The refusals on-demand always moved on from move it on to the next region too.
    Anything else may have been accepted, and must not buy a second host elsewhere."""
    head = type_order("arm64")[0]
    for code, falls_back in (("InsufficientInstanceCapacity", True), ("VcpuLimitExceeded", True),
                             ("InstanceLimitExceeded", True), ("UnauthorizedOperation", False)):
        regions = two_regions(ohio_errors=refusing([OHIO_A, OHIO_B], error=FakeClientError(code)))
        try:
            region_webhook(regions)["launch_runner"]("arm64", market="on-demand")
            launched = True
        except Exception:
            launched = False
        ohio, west = len(regions["us-east-2"].ops("run_instances")), launched_pools(regions["us-west-1"])
        if falls_back:
            assert launched and ohio == 6 and west == [(SUBNET_C, head)], (code, ohio, west)
        else:
            assert not launched and ohio == 1 and west == [], (code, ohio, west)
    # Refused everywhere: every pool of both regions asked once, then the on-demand verdict.
    regions = two_regions(ohio_errors=refusing([OHIO_A, OHIO_B], error=FakeClientError("VcpuLimitExceeded")),
                          west_errors=refusing([SUBNET_C, SUBNET_A], error=FakeClientError("VcpuLimitExceeded")))
    module = region_webhook(regions)
    try:
        module["launch_runner"]("arm64", market="on-demand")
    except module["OnDemandCapacityUnavailable"]:
        pass
    else:
        raise AssertionError("an on-demand launch refused in every region reported success")
    assert [len(fake.ops("run_instances")) for fake in regions.values()] == [6, 6]


def case_a_batch_does_not_ask_a_refusing_region_again():
    """failed_here carries across regions: the batch's second launch goes straight to the
    next region instead of asking the six Ohio pools that just refused."""
    regions = two_regions(ohio_errors=refusing([OHIO_A, OHIO_B]))
    event = {"body": json.dumps({"action": "queued", "workflow_job": {"labels": ["ARM64"]},
                                 "launch_count": 2})}
    result = region_webhook(regions)["handler"](event, None)
    assert "Launched 2 arm64 runner(s)" in result["body"], result
    assert len(regions["us-east-2"].ops("run_instances")) == 6, launched_pools(regions["us-east-2"])
    assert len(regions["us-west-1"].ops("run_instances")) == 2, launched_pools(regions["us-west-1"])


class ClockedEC2(FakeEC2):
    """Each RunInstances call takes `seconds` on a shared fake clock."""

    def __init__(self, clock, seconds, **kw):
        super().__init__(**kw)
        self.clock, self.seconds = clock, seconds

    def run_instances(self, **kw):
        self.clock[0] += self.seconds
        return super().run_instances(**kw)


def case_the_next_region_is_tried_only_with_time_left_in_the_invocation():
    """A Lambda timeout cannot be caught. A call starts only with LAUNCH_CALL_SECONDS and
    LAUNCH_FINISH_SECONDS before the deadline, so a slow walk ends the launch, not the invocation."""
    # Each Ohio call takes 3 s; `reserve` is the time a call and the work after it are given.
    # With 12 s plus the reserve the fifth Ohio call (at 12 s) is the last. With 15 s plus the
    # reserve every Ohio pool fits (the sixth starts at 15 s) and the walk stops at 18 s, before
    # even the us-west-1 AMI lookup. With 18 s plus the reserve it reaches us-west-1 and launches.
    reserve = region_webhook(two_regions())["LAUNCH_CALL_SECONDS"] + region_webhook(two_regions())["LAUNCH_FINISH_SECONDS"]
    for start_by, ohio_calls, reaches_west in ((12, 5, False), (15, 6, False), (18, 6, True)):
        deadline = float(start_by + reserve)
        clock = [0.0]
        regions = {"us-east-2": ClockedEC2(clock, 3, run_instances_errors=refusing([OHIO_A, OHIO_B])),
                   "us-west-1": ClockedEC2(clock, 3)}
        module = region_webhook(regions)
        module["time"] = types.SimpleNamespace(monotonic=lambda: clock[0])
        try:
            module["launch_runner"]("arm64", deadline=deadline)
            launched = True
        except Exception as e:
            launched = False
            assert "InsufficientInstanceCapacity" in str(e), e
        west = regions["us-west-1"]
        assert launched is reaches_west, (deadline, launched)
        assert len(regions["us-east-2"].ops("run_instances")) == ohio_calls, deadline
        assert bool(west.ops("describe_images")) is reaches_west, (deadline, west.calls)
        assert bool(west.ops("run_instances")) is reaches_west, (deadline, west.calls)
    # No time at all: nothing is looked up or launched, and the reason says so.
    regions = two_regions()
    module = region_webhook(regions)
    context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: 5000,
                                    invoked_function_arn="arn:aws:lambda:us-west-1:1:function:github-runner-webhook")
    event = {"body": json.dumps({"action": "queued", "workflow_job": {"labels": ["ARM64"]}})}
    try:
        module["handler"](event, context)
    except Exception as e:
        assert "too little of the invocation left" in str(e), e
    else:
        raise AssertionError("a launch walk started with 5 s of the invocation left")
    assert not any(fake.ops("run_instances") or fake.ops("describe_images") for fake in regions.values())


def case_launch_calls_fit_the_time_they_are_given():
    """One bounded call per attempt, inside LAUNCH_CALL_SECONDS, and a call plus the work
    after it inside the function's own timeout."""
    module = region_webhook(two_regions())
    config = module["LAUNCH_CLIENT"]
    assert config.retries == {"total_max_attempts": 1}, config
    assert config.connect_timeout + config.read_timeout <= module["LAUNCH_CALL_SECONDS"], config
    function = re.search(r'^resource "aws_lambda_function" "runner_webhook" \{\n.*?^\}', TF_FILE.read_text(),
                         re.M | re.S).group()
    timeout = int(re.search(r"\n  timeout\s*=\s*(\d+)\n", function).group(1))
    assert module["LAUNCH_CALL_SECONDS"] + module["LAUNCH_FINISH_SECONDS"] < timeout, timeout
    # A launch client in every runner region, and only those.
    assert set(module["launch_ec2"]) == {"us-east-2", "us-west-1"}, module["launch_ec2"]
    # The refusal memory's one write after the last call fits the time left for finishing.
    memory = module["REFUSAL_MEMORY_CLIENT"]
    assert memory.retries == {"total_max_attempts": 1}, memory
    assert memory.connect_timeout + memory.read_timeout < module["LAUNCH_FINISH_SECONDS"], memory
    # ... and the memory has a client of its own with that config, not the default DynamoDB one.
    memory_clients = [kw for service, kw in module["_test_client_options"]
                      if service == "dynamodb" and kw.get("config") is memory]
    assert memory_clients == [{"region_name": "us-west-1", "config": memory}], module["_test_client_options"]


OHIO_C = "subnet-use2c"
# The live shape: three Ohio subnets, then us-west-1c and us-west-1a.
OHIO_THREE_AZS = [
    {"region": "us-east-2", "security_group_id": "sg-ohio",
     "subnets": [{"subnet_id": OHIO_A, "availability_zone": "us-east-2a"},
                 {"subnet_id": OHIO_B, "availability_zone": "us-east-2b"},
                 {"subnet_id": OHIO_C, "availability_zone": "us-east-2c"}]},
    LAUNCH_NETWORKS[1],
]


def memory_pools(dynamodb, arch, market="spot"):
    """The pools the refusal memory holds for arch and market, as {"AZ|type": until}."""
    item = dynamodb.items.get(f"refused-pools#{arch}#{market}", {})
    return {name: int(value["N"]) for name, value in item.items() if name != "InstanceArn"}


def x86_walk(dynamodb, refusal_seconds, now=NOW, start=2.8):
    """One x86 spot launch in a 30 s invocation, as measured on 2026-11-12: Ohio refuses every
    x86 pool, us-west-1c too, us-west-1a has capacity, every call takes refusal_seconds, and the
    walk starts `start` seconds into the invocation. (launched, Ohio's pools, us-west-1's pools)."""
    clock = [start]
    capacity = FakeClientError("InsufficientInstanceCapacity")
    ohio = ClockedEC2(clock, refusal_seconds,
                      run_instances_errors=refusing([OHIO_A, OHIO_B, OHIO_C], "x86_64", capacity))
    west = ClockedEC2(clock, refusal_seconds, run_instances_errors=refusing([SUBNET_C], "x86_64", capacity))
    ohio.runner_ami, west.runner_ami = "ami-ohio", "ami-west"
    module = region_webhook({"us-east-2": ohio, "us-west-1": west}, dynamodb=dynamodb, now=now,
                            env={"LAUNCH_NETWORKS": json.dumps(OHIO_THREE_AZS)})
    module["time"] = types.SimpleNamespace(monotonic=lambda: clock[0])
    try:
        module["launch_runner"]("x86_64", deadline=30.0)
        launched = True
    except Exception as e:
        assert "InsufficientInstanceCapacity" in str(e), e
        launched = False
    return launched, launched_pools(ohio), launched_pools(west)


def case_remembered_refusals_send_the_next_invocation_straight_to_us_west_1():
    """failed_here lasts one invocation, so every delivery and poll walked Ohio's 12 refusing
    x86 pools first (about 1 s each, ending 13 to 15 s in) and us-west-1a x86 was never reached.
    Remembered for REFUSED_POOL_SECONDS, the refusals cost one walk."""
    types_ = type_order("x86_64")
    ohio_pools = {f"{az}|{t}" for az in ("us-east-2a", "us-east-2b", "us-east-2c") for t in types_}
    west_c = {f"us-west-1c|{t}" for t in types_}
    until = int(NOW.timestamp()) + 600

    # At the measured 1.0 s the first walk only just reaches us-west-1a; the next goes straight there.
    dynamodb = FakeDynamoDB()
    launched, ohio, west = x86_walk(dynamodb, 1.0)
    assert launched and len(ohio) == 12, (launched, ohio, west)
    assert west == [(SUBNET_C, t) for t in types_] + [(SUBNET_A, types_[0])], west
    assert memory_pools(dynamodb, "x86_64") == {pool: until for pool in ohio_pools | west_c}, memory_pools(dynamodb, "x86_64")
    launched, ohio, west = x86_walk(dynamodb, 1.0)
    assert launched and ohio == [] and west == [(SUBNET_A, types_[0])], (launched, ohio, west)

    # At 1.2 s the first walk runs out of time in us-west-1c; the second launches in us-west-1a.
    dynamodb = FakeDynamoDB()
    launched, ohio, west = x86_walk(dynamodb, 1.2)
    assert not launched and len(ohio) == 12 and SUBNET_A not in {s for s, _ in west}, (launched, ohio, west)
    launched, ohio, west = x86_walk(dynamodb, 1.2)
    assert launched and ohio == [] and west[-1] == (SUBNET_A, types_[0]), (launched, ohio, west)

    # Once they expire, Ohio is asked first again.
    launched, ohio, west = x86_walk(dynamodb, 1.0, now=NOW + timedelta(seconds=601))
    assert ohio[:1] == [(OHIO_A, types_[0])], ohio


def case_a_refusal_memory_that_cannot_be_read_or_written_still_launches():
    """The memory only orders the walk: a failed read is an empty memory and a failed write is
    logged, and the launch goes on exactly as without it."""
    head = type_order("arm64")[0]
    error = FakeClientError("ProvisionedThroughputExceededException")
    capacity = FakeClientError("InsufficientInstanceCapacity")
    for dynamodb in (FakeDynamoDB(get_error=error, update_error=error),
                     FakeDynamoDB([{"InstanceArn": {"S": "refused-pools#arm64#spot"},
                                    f"us-east-2a|{head}": {"S": "not a number"}, "garbage": {"N": "9999999999"},
                                    f"|{head}": {"N": "9999999999"}}])):
        regions = two_regions(ohio_errors=refusing([OHIO_A, OHIO_B], error=capacity))
        instance_id, _ = region_webhook(regions, dynamodb=dynamodb)["launch_runner"]("arm64")
        assert launched_pools(regions["us-east-2"])[0] == (OHIO_A, head), launched_pools(regions["us-east-2"])
        assert launched_pools(regions["us-west-1"]) == [(SUBNET_C, head)], launched_pools(regions["us-west-1"])


def case_only_capacity_and_quota_refusals_are_remembered_and_per_market():
    """A throttle or an unknown outcome is not a verdict on the pool, and a spot refusal says
    nothing about on-demand capacity."""
    head = type_order("arm64")[0]
    errors = {**refusing([OHIO_A], error=FakeClientError("MaxSpotInstanceCountExceeded")),
              **refusing([OHIO_B], error=FakeClientError("RequestLimitExceeded"))}
    dynamodb = FakeDynamoDB()
    # No code at all in us-west-1c: an unknown outcome, which spot moves on from.
    regions = two_regions(ohio_errors=errors, west_errors={(SUBNET_C, head): "read timeout"})
    region_webhook(regions, dynamodb=dynamodb)["launch_runner"]("arm64")
    assert launched_pools(regions["us-west-1"])[:1] == [(SUBNET_C, head)], launched_pools(regions["us-west-1"])
    assert set(memory_pools(dynamodb, "arm64")) == {f"us-east-2a|{t}" for t in type_order("arm64")}, \
        memory_pools(dynamodb, "arm64")
    # The on-demand walk still starts with the pool spot just found out of quota.
    regions = two_regions()
    region_webhook(regions, dynamodb=dynamodb)["launch_runner"]("arm64", market="on-demand")
    assert launched_pools(regions["us-east-2"]) == [(OHIO_A, head)], launched_pools(regions["us-east-2"])
    assert memory_pools(dynamodb, "arm64", "on-demand") == {}


def memory_calls(dynamodb, op):
    return [kw for kw in dynamodb.ops(op) if kw["Key"]["InstanceArn"]["S"].startswith("refused-pools#")]


def case_a_failed_refusal_memory_call_turns_it_off_for_the_rest_of_the_invocation():
    """A table that cannot answer costs one bounded call per invocation, not one per refusal,
    and a later invocation (the same warm container) uses the memory again."""
    head = type_order("arm64")[0]
    capacity = FakeClientError("InsufficientInstanceCapacity")
    error = FakeClientError("ProvisionedThroughputExceededException")
    batch = {"body": json.dumps({"action": "queued", "workflow_job": {"labels": ["ARM64"]}, "launch_count": 2})}

    # Writes fail: the first refusal's write is the only one tried.
    dynamodb = FakeDynamoDB(update_error=error)
    regions = two_regions(ohio_errors=refusing([OHIO_A, OHIO_B], error=capacity))
    region_webhook(regions, dynamodb=dynamodb)["launch_runner"]("arm64")
    assert len(regions["us-east-2"].ops("run_instances")) == 6
    assert len(memory_calls(dynamodb, "update_item")) == 1, memory_calls(dynamodb, "update_item")
    assert launched_pools(regions["us-west-1"]) == [(SUBNET_C, head)], launched_pools(regions["us-west-1"])

    # The read fails: a batch of two neither reads again nor writes.
    dynamodb = FakeDynamoDB(get_error=error)
    regions = two_regions(ohio_errors=refusing([OHIO_A, OHIO_B], error=capacity))
    module = region_webhook(regions, dynamodb=dynamodb)
    result = module["handler"](batch, None)
    assert "Launched 2 arm64 runner(s)" in result["body"], result
    assert len(memory_calls(dynamodb, "get_item")) == 1, memory_calls(dynamodb, "get_item")
    assert memory_calls(dynamodb, "update_item") == []
    # The next invocation of the same module starts with the memory on again.
    dynamodb.get_error = None
    module["handler"](batch, None)
    assert len(memory_calls(dynamodb, "get_item")) >= 2, memory_calls(dynamodb, "get_item")


def case_nothing_is_remembered_for_a_pool_with_no_known_az():
    """In the SUBNET_ID environment a pool's AZ is unknown, and a refusal recorded there would
    match every AZ. Neither written nor read: a row's attribute must name an AZ and a type."""
    head, second = type_order()[:2]
    dynamodb = FakeDynamoDB()
    ec2 = FakeEC2(run_instances_errors={head: FakeClientError("InsufficientInstanceCapacity")})
    webhook(ec2, dynamodb=dynamodb, env={"LAUNCH_SUBNETS": "", "SUBNET_ID": "subnet-legacy"})["launch_runner"]("x86_64")
    assert launched_pools(ec2) == [("subnet-legacy", head), ("subnet-legacy", second)], launched_pools(ec2)
    assert memory_calls(dynamodb, "update_item") == [] and memory_pools(dynamodb, "x86_64") == {}
    future, past = str(int(NOW.timestamp()) + 60), str(int(NOW.timestamp()) - 1)
    dynamodb = FakeDynamoDB([{"InstanceArn": {"S": "refused-pools#x86_64#spot"},
                              f"us-east-2a|{head}": {"N": future}, f"us-east-2b|{head}": {"N": past},
                              f"|{head}": {"N": future}, "us-east-2a|": {"N": future}, "garbage": {"N": future},
                              f"us-east-2c|{head}": {"S": future}}])
    module = webhook(FakeEC2(), dynamodb=dynamodb)
    assert module["remembered_refusals"]("x86_64", "spot") == {("us-east-2a", head)}


def case_regions_stay_in_list_order_whatever_order_a_region_s_zones_are_in():
    """Anything that reorders the subnets before launch_candidates (a spread across zones)
    cannot move the next region's pools ahead of the primary's: in_region_order is stable
    within a region."""
    module = region_webhook(two_regions())
    networks = module["get_launch_networks"]()
    ohio_a, ohio_b, west_c, west_a = [subnet for _, _, subnets in networks for subnet in subnets]
    assert (ohio_a, west_c) == ((OHIO_A, "us-east-2a"), (SUBNET_C, "us-west-1c"))
    assert module["in_region_order"]([west_a, ohio_b, west_c, ohio_a], networks) == [ohio_b, ohio_a, west_a, west_c]
    # In a launch: the subnets reach launch_candidates reversed, us-west-1's first.
    regions = two_regions()
    module = region_webhook(regions)
    candidates = module["launch_candidates"]
    module["launch_candidates"] = (lambda arch, subnets, failed=(), networks=():
                                   candidates(arch, subnets[::-1], failed, networks))
    module["launch_runner"]("arm64")
    assert launched_pools(regions["us-east-2"]) == [(OHIO_B, type_order("arm64")[0])], launched_pools(regions["us-east-2"])
    assert regions["us-west-1"].ops("run_instances") == [], launched_pools(regions["us-west-1"])


def case_unusable_launch_networks_refuse_before_allocating_metal():
    good = LAUNCH_NETWORKS
    for value in ("not json", "null", "[]", "{}", '"us-east-2"', json.dumps([{"region": "us-east-2"}]),
                  json.dumps([dict(good[0], region="eu-west-1")]),             # a region this controller does not reap
                  json.dumps([dict(good[0], region={})]),
                  json.dumps([good[0], good[0]]),                              # a region twice
                  json.dumps([good[0], dict(good[1], subnets=good[0]["subnets"])]),  # a subnet twice
                  json.dumps([dict(good[0], subnets=[])]),
                  json.dumps([dict(good[0], security_group_id="")]),
                  json.dumps([dict(good[0], subnets=[{"subnet_id": OHIO_A}])]),
                  json.dumps([dict(good[0], subnets=[{"subnet_id": 7, "availability_zone": "us-east-2a"}])])):
        regions, github = two_regions(), FakeGitHub()
        module = region_webhook(regions, github=github, env={"LAUNCH_NETWORKS": value})
        try:
            module["launch_runner"]("arm64")
        except RuntimeError:
            pass
        else:
            raise AssertionError(f"LAUNCH_NETWORKS={value!r} was accepted")
        assert not any(fake.ops("run_instances") for fake in regions.values()), value
        assert not any("registration-token" in url for url in github.requests), value


def case_terraform_hands_the_launcher_every_listed_region_in_order():
    vpc = (TF_FILE.parent / "runner-vpc.tf").read_text()
    source = TF_FILE.read_text()
    assert re.search(r"\n      LAUNCH_NETWORKS = jsonencode\(local\.runner_fcvm_launch_networks\)\n", source)
    networks = re.search(r"\n  runner_fcvm_launch_networks = (.*?\n  \}\] : \[\])\n", vpc, re.S).group(1)
    assert networks.startswith("var.enable_github_runner ? [for r in local.runner_regions : {"), networks
    for line in ("region            = r",
                 "security_group_id = local.runner_networks[r].security_group.id",
                 "subnets           = [for subnet in local.runner_networks[r].subnets : "
                 "{ subnet_id = subnet.id, availability_zone = subnet.availability_zone }]"):
        assert line in networks, (line, networks)


# --------------------------------------------------------------------------
# Cases: a stream of jobs on a warm host
# --------------------------------------------------------------------------

WARM = "i-0123456789abcdef1"
WARM_TOO = "i-0123456789abcdef2"
NOW_EPOCH = int(NOW.timestamp())
STREAM_SSM_USER_DATA = base64.b64encode(gzip.compress(
    b'#!/bin/bash\nREGISTRATION_TABLE="github-runner-registration"\n'
    b'BOOTSTRAP_PARAM="/github-runner/bootstrap/$INSTANCE_ID"\n'
    b'ExecStart=/usr/local/sbin/fcvm-runner-job next\n'
)).decode()


def stream_host(instance_id=WARM, arch="arm64", age_minutes=90, state="running", protocol="ddb-v2"):
    """A runner whose user data registers again after a job, between jobs."""
    return instance(instance_id, "c7gd.metal" if arch == "arm64" else "r5d.metal", state,
                    age_minutes, arch=arch, tags={"RunnerRegistrationProtocol": protocol})


def stream_row(instance_id=WARM, runner_id=77, available_until=None, claimed_at=None):
    item = registered_item(instance_id, runner_id)
    if available_until is not None:
        item["AvailableUntil"] = {"N": str(available_until)}
    if claimed_at is not None:
        item["ClaimedAt"] = {"N": str(claimed_at)}
    return item


def stream_item(dynamodb, instance_id=WARM):
    return dynamodb.items[instance_arn(instance_id)]


COMPLETED_RUN = 4001


def completed_event(instance_id=WARM, arch="arm64", runner_id=77, conclusion="success",
                    completed_seconds_ago=10, runner_name=None, run_id=COMPLETED_RUN):
    labels = ["self-hosted", "Linux", "X64" if arch == "x86_64" else "ARM64"]
    return {"body": json.dumps({"action": "completed", "workflow_job": {
        "runner_name": runner_name or f"runner-{instance_id}", "runner_id": runner_id, "run_id": run_id,
        "labels": labels, "conclusion": conclusion,
        "completed_at": (NOW - timedelta(seconds=completed_seconds_ago)).isoformat()}})}


def queued_event(arch="arm64", launch_count=None):
    body = {"action": "queued", "workflow_job": {
        "labels": ["self-hosted", "Linux", "X64" if arch == "x86_64" else "ARM64"]}}
    if launch_count is not None:
        body["launch_count"] = launch_count
    return {"body": json.dumps(body)}


def queue_of(arch="arm64", queued=1, run_id=5001):
    """FakeGitHub arguments for one in-progress run holding `queued` queued jobs."""
    return {"runs": [run(run_id, "in_progress")],
            "jobs": {run_id: [job("queued", arch)] * queued + [job("in_progress", arch)]}}


def bootstrap_names(ssm):
    return [put["Name"] for put in ssm.puts]


def reuse(ec2, **kw):
    """The webhook source as github-runner-reuse runs it, with a recording Lambda client."""
    kw.setdefault("github", FakeGitHub())
    kw.setdefault("lambda_client", FakeLambdaClient())
    return load_lambda(WEBHOOK_SRC, ec2, kw.pop("ssm", FakeSSM()), **kw)


def as_handoff(event):
    """What the webhook hands github-runner-reuse for a completed delivery."""
    return {"workflow_job": json.loads(event["body"])["workflow_job"]}


def case_a_completed_job_hands_its_warm_host_the_next_queued_job():
    """Queued work the pool cannot absorb goes to the host that just finished.

    Three hops, each run as Lambda runs it. The webhook answers the delivery and
    hands the job to github-runner-reuse without a read. The reuse function opens
    the host's window and, seeing more queued work than idle and starting runners
    can take, asks the webhook for a claim. The webhook, the one function that
    decides capacity, claims the host and brokers its instance-bound credential.
    """
    ssm, dynamodb, ec2 = FakeSSM(), FakeDynamoDB([stream_row()]), FakeEC2([stream_host()])
    github, front, back = FakeGitHub(**queue_of(queued=2)), FakeLambdaClient(), FakeLambdaClient()
    accepted = webhook(ec2, ssm=ssm, dynamodb=dynamodb, github=github,
                       lambda_client=front)["handler"](completed_event(), None)
    assert accepted == {"statusCode": 202, "body": f"Checking runner-{WARM} for reuse"}, accepted
    (handoff,) = front.calls
    assert handoff["FunctionName"] == "github-runner-reuse", handoff
    assert handoff["InvocationType"] == "Event", handoff

    checked = reuse(ec2, ssm=ssm, dynamodb=dynamodb, github=github,
                    lambda_client=back)["reuse_handler"](json.loads(handoff["Payload"]), None)
    assert checked["statusCode"] == 202, checked
    (request,) = back.calls
    assert request["FunctionName"] == "github-runner-webhook", request
    assert request["InvocationType"] == "Event", request
    assert back.invokes == [{"action": "queued", "workflow_job": {"labels": ["self-hosted", "Linux", "ARM64"]},
                             "queued_jobs": 1, "launch_count": 1, "claim_only": True}], back.invokes
    assert ssm.puts == [] and "ClaimedAt" not in stream_item(dynamodb), (ssm.puts, stream_item(dynamodb))

    result = webhook(ec2, ssm=ssm, dynamodb=dynamodb, github=github)["handler"](
        json.loads(request["Payload"]), None)
    assert result["body"] == f"Reused 1 warm arm64 host(s): {WARM}", result
    assert bootstrap_names(ssm) == [f"/github-runner/bootstrap/{WARM}"], ssm.puts
    tags = {t["Key"]: t["Value"] for t in ssm.puts[0]["Tags"]}
    assert tags["InstanceArn"] == instance_arn(WARM), tags
    item = stream_item(dynamodb)
    assert item["ClaimedAt"] == {"N": str(NOW_EPOCH)}, item
    assert item["AvailableUntil"] == {"N": str(NOW_EPOCH - 10 + 120)}, item
    assert not ec2.ops("run_instances"), ec2.calls


def case_the_webhook_hands_a_completed_job_on_without_reading_anything():
    """The webhook's one execution is never held by a reuse check."""
    ec2, ssm, dynamodb = FakeEC2([stream_host()]), FakeSSM(), FakeDynamoDB([stream_row()])
    github, front = FakeGitHub(**queue_of(queued=3)), FakeLambdaClient()
    result = webhook(ec2, ssm=ssm, dynamodb=dynamodb, github=github,
                     lambda_client=front)["handler"](completed_event(), None)
    assert result["statusCode"] == 202, result
    assert (ec2.calls, dynamodb.calls, github.requests, ssm.journal) == ([], [], [], []), \
        (ec2.calls, dynamodb.calls, github.requests, ssm.journal)
    assert json.loads(front.calls[0]["Payload"]) == {"workflow_job": {
        "runner_name": f"runner-{WARM}", "runner_id": 77, "run_id": COMPLETED_RUN,
        "labels": ["self-hosted", "Linux", "ARM64"], "conclusion": "success",
        "completed_at": (NOW - timedelta(seconds=10)).isoformat()}}, front.calls
    for event in (completed_event(conclusion="failure"), completed_event(runner_name="GitHub Actions 12")):
        skipped = FakeLambdaClient()
        ignored = webhook(FakeEC2(), lambda_client=skipped)["handler"](event, None)
        assert ignored["statusCode"] == 200 and skipped.calls == [], (ignored, skipped.calls)
    refused = webhook(FakeEC2(), lambda_client=FakeLambdaClient(error=OSError("Lambda unavailable")))[
        "handler"](completed_event(), None)
    assert refused["statusCode"] == 503, refused


def case_a_completed_job_with_nothing_waiting_holds_its_host_for_a_queued_event():
    dynamodb, github, back = FakeDynamoDB([stream_row()]), FakeGitHub(), FakeLambdaClient()
    result = reuse(FakeEC2([stream_host()]), dynamodb=dynamodb, github=github,
                   lambda_client=back)["reuse_handler"](as_handoff(completed_event()), None)
    assert result["statusCode"] == 200, result
    assert result["body"].startswith(f"Holding runner-{WARM}"), result
    assert back.calls == [], back.calls
    item = stream_item(dynamodb)
    assert item["AvailableUntil"] == {"N": str(NOW_EPOCH - 10 + 120)}, item
    assert "ClaimedAt" not in item, item
    assert not any("registration-token" in url for url in github.requests), github.requests


def case_queued_work_the_idle_pool_already_covers_does_not_take_the_warm_host():
    """One queued job and one idle online runner: that runner takes it."""
    idle = instance(WARM_TOO, "c7gd.metal", "running", 60, arch="arm64")
    github = FakeGitHub(runners=[{"id": 9, "name": f"runner-{WARM_TOO}", "status": "online",
                                  "busy": False}], **queue_of(queued=1))
    dynamodb, back = FakeDynamoDB([stream_row()]), FakeLambdaClient()
    result = reuse(FakeEC2([stream_host(), idle]), dynamodb=dynamodb, github=github,
                   lambda_client=back)["reuse_handler"](as_handoff(completed_event()), None)
    assert result["body"].startswith(f"Holding runner-{WARM}"), result
    assert back.calls == [], back.calls


def case_a_completed_event_hands_out_nothing_it_cannot_prove():
    """Every guard on the completed path, each with queued work waiting behind it."""
    variants = [
        ("a GitHub-hosted runner", {"event": completed_event(runner_name="GitHub Actions 12")}),
        ("a failed job", {"event": completed_event(conclusion="failure")}),
        ("a cancelled job", {"event": completed_event(conclusion="cancelled")}),
        ("a timed-out job", {"event": completed_event(conclusion="timed_out")}),
        ("a reuse window that has closed", {"event": completed_event(completed_seconds_ago=91)}),
        ("a ddb-v1 host", {"host": stream_host(protocol="ddb-v1")}),
        ("a host past the soft cap", {"host": stream_host(age_minutes=12 * 60 + 1)}),
        ("a host that is shutting down", {"host": stream_host(state="shutting-down")}),
        ("a job for the other architecture", {"event": completed_event(arch="x86_64")}),
        ("a row that names a later runner", {"item": stream_row(runner_id=78)}),
        ("a window already open", {"item": stream_row(available_until=NOW_EPOCH + 60)}),
    ]
    for label, variant in variants:
        item = variant.get("item", stream_row())
        window_before = item.get("AvailableUntil")
        dynamodb, back = FakeDynamoDB([item]), FakeLambdaClient()
        result = reuse(FakeEC2([variant.get("host", stream_host())]), dynamodb=dynamodb,
                       github=FakeGitHub(**queue_of(queued=3)), lambda_client=back)["reuse_handler"](
                           as_handoff(variant.get("event", completed_event())), None)
        assert result["statusCode"] == 200, (label, result)
        assert back.calls == [], (label, back.calls)
        assert stream_item(dynamodb).get("AvailableUntil") == window_before, (label, stream_item(dynamodb))
        assert "ClaimedAt" not in stream_item(dynamodb), (label, stream_item(dynamodb))


def case_a_host_that_ran_anything_but_main_is_never_offered_again():
    """#1102: a host that ran a pull request's code powers off; the next job starts clean.

    Its /mnt/fcvm-btrfs, ~/.cargo and ~/.rustup outlive the job, and the job had passwordless
    sudo, so only a host whose run GitHub records as ejc3/fcvm main is offered again.
    """
    untrusted = [
        ("a pull request", {COMPLETED_RUN: trusted_run_record(COMPLETED_RUN, event="pull_request",
                                                              head_branch="feature")}),
        ("a pull request from a branch named main", {COMPLETED_RUN: trusted_run_record(
            COMPLETED_RUN, event="pull_request")}),
        ("pull_request_target", {COMPLETED_RUN: trusted_run_record(COMPLETED_RUN, event="pull_request_target")}),
        ("a push to another branch", {COMPLETED_RUN: trusted_run_record(COMPLETED_RUN, head_branch="deps/update")}),
        ("a dispatch on another branch", {COMPLETED_RUN: trusted_run_record(
            COMPLETED_RUN, event="workflow_dispatch", head_branch="experiment")}),
        ("main of a fork", {COMPLETED_RUN: trusted_run_record(COMPLETED_RUN, head_repository="someone/fcvm")}),
        ("a run record with no head repository", {COMPLETED_RUN: {"id": COMPLETED_RUN, "event": "push",
                                                                  "head_branch": "main"}}),
        ("another run's record", {COMPLETED_RUN: trusted_run_record(COMPLETED_RUN + 1)}),
        ("a run that cannot be read", {COMPLETED_RUN: None}),
    ]
    variants = [(label, {"run_records": records}, completed_event()) for label, records in untrusted]
    variants.append(("a job that names no run", {}, completed_event(run_id=None)))
    for label, github_kw, event in variants:
        dynamodb, back = FakeDynamoDB([stream_row()]), FakeLambdaClient()
        result = reuse(FakeEC2([stream_host()]), dynamodb=dynamodb,
                       github=FakeGitHub(**queue_of(queued=3), **github_kw), lambda_client=back)["reuse_handler"](
                           as_handoff(event), None)
        assert result["statusCode"] == 200 and result["body"].startswith(f"Not reusing runner-{WARM}"), (label, result)
        assert back.calls == [], (label, back.calls)
        assert "AvailableUntil" not in stream_item(dynamodb), (label, stream_item(dynamodb))

    no_token = reuse(FakeEC2([stream_host()]), ssm=FakeSSM(pat="placeholder"),
                     dynamodb=FakeDynamoDB([stream_row()]), github=FakeGitHub(**queue_of(queued=3)))[
                         "reuse_handler"](as_handoff(completed_event()), None)
    assert no_token["body"] == f"Not reusing runner-{WARM}: no GitHub token to read its workflow run", no_token

    for event in ("push", "schedule", "workflow_dispatch"):
        dynamodb, back = FakeDynamoDB([stream_row()]), FakeLambdaClient()
        result = reuse(FakeEC2([stream_host()]), dynamodb=dynamodb, lambda_client=back,
                       github=FakeGitHub(**queue_of(queued=3), run_records={
                           COMPLETED_RUN: trusted_run_record(COMPLETED_RUN, event=event)}))["reuse_handler"](
                           as_handoff(completed_event()), None)
        assert result["statusCode"] == 202 and len(back.calls) == 1, (event, result, back.calls)


def case_a_queue_check_that_cannot_finish_hands_out_nothing():
    dynamodb, back = FakeDynamoDB([stream_row()]), FakeLambdaClient()
    module = reuse(FakeEC2([stream_host()]), dynamodb=dynamodb,
                   github=FakeGitHub(**queue_of(queued=3)), lambda_client=back)
    answered = module["github_get"]

    def runs_unreachable(pat, url):
        # The queue listings, not the one run the completed job came from.
        if "/actions/runs?" in url or url.endswith("/jobs?filter=latest&per_page=100"):
            raise OSError("GitHub is unreachable")
        return answered(pat, url)

    module["github_get"] = runs_unreachable
    result = module["reuse_handler"](as_handoff(completed_event()), None)
    assert result["body"].startswith(f"Holding runner-{WARM}"), result
    assert back.calls == [], back.calls


def case_a_claim_only_request_claims_a_warm_host_or_nothing():
    """github-runner-reuse's request never launches, and a miss is not starvation."""
    request = {"body": json.dumps({"action": "queued",
                                   "workflow_job": {"labels": ["self-hosted", "Linux", "ARM64"]},
                                   "queued_jobs": 1, "launch_count": 1, "claim_only": True}),
               "headers": {}}
    ssm, ec2 = FakeSSM(), FakeEC2([stream_host()])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        missed = webhook(ec2, ssm=ssm, dynamodb=FakeDynamoDB([stream_row()]))["handler"](request, None)
    assert missed["body"] == "No warm arm64 host left to claim", missed
    assert not ec2.ops("run_instances") and ssm.puts == [], (ec2.calls, ssm.puts)
    line = json.loads(buf.getvalue().strip().splitlines()[-1])
    assert line["decision"] == "reuse-missed" and line["ScaleUpStarved"] == 0, line
    claimed = webhook(ec2, ssm=ssm, dynamodb=FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 100)]))[
        "handler"](request, None)
    assert claimed["body"] == f"Reused 1 warm arm64 host(s): {WARM}", claimed


def case_a_public_delivery_cannot_ask_for_claim_only():
    """claim_only, like launch_count, is honoured only on an IAM-authed direct invoke."""
    import hmac as hmac_mod
    import hashlib
    secret = "testsecret"
    body = json.dumps({"action": "queued", "claim_only": True,
                       "workflow_job": {"labels": ["self-hosted", "Linux", "ARM64"]}})
    sig = "sha256=" + hmac_mod.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    ec2 = FakeEC2([])
    result = webhook(ec2, env={"WEBHOOK_SECRET": secret})["handler"](
        {"body": body, "requestContext": {}, "headers": {"x-hub-signature-256": sig}}, None)
    assert result["body"].startswith("Launched 1 arm64 runner(s)"), result


def case_run_instances_is_made_without_botocore_retries():
    """An exhausted spot pool costs one call, not four retries of the same pool.

    On 2026-09-13 botocore retried InsufficientInstanceCapacity four times per pool
    ("reached max retries: 4"), 7 to 15 seconds each, and invocations ran into the
    30-second timeout while the webhook's single execution was held.
    """
    describer, launcher = FakeEC2(), FakeEC2()
    module = load_lambda(WEBHOOK_SRC, describer, FakeSSM(), github=FakeGitHub(), launch_ec2=launcher)
    module["launch_runner"]("arm64")
    assert len(launcher.ops("run_instances")) == 1, launcher.calls
    assert describer.ops("run_instances") == [], describer.calls
    retries = [kw["config"].retries for service, kw in module["_test_client_options"]
               if service == "ec2" and "config" in kw]
    assert retries == [{"total_max_attempts": 1}], retries


def case_completed_jobs_are_checked_in_a_separate_single_execution_function():
    source = TF_FILE.read_text()

    def resource(kind, name):
        return re.search(r'^resource "' + kind + r'" "' + name + r'" \{\n.*?^\}', source, re.M | re.S).group()

    hook_fn = resource("aws_lambda_function", "runner_webhook")
    reuse_fn = resource("aws_lambda_function", "runner_reuse")
    reuse_queue = resource("aws_lambda_function_event_invoke_config", "runner_reuse")
    assert re.search(r'reserved_concurrent_executions = 1\n', hook_fn), hook_fn
    assert re.search(r'REUSE_FUNCTION\s*=\s*aws_lambda_function\.runner_reuse\[0\]\.function_name', hook_fn)
    for pattern in (r'filename\s*=\s*data\.archive_file\.runner_webhook\.output_path',
                    r'handler\s*=\s*"lambda_function\.reuse_handler"',
                    r'function_name\s*=\s*"github-runner-reuse"',
                    r'reserved_concurrent_executions = 1\n',
                    r'WEBHOOK_FUNCTION\s*=\s*"github-runner-webhook"'):
        assert re.search(pattern, reuse_fn), (pattern, reuse_fn)
    assert re.search(r'maximum_retry_attempts\s*=\s*0', reuse_queue), reuse_queue
    assert re.search(r'maximum_event_age_in_seconds\s*=\s*120', reuse_queue), reuse_queue
    assert '["github-runner-webhook", "github-runner-reuse"] : "arn:aws:lambda:' in source
    assert '"github-runner-webhook", "github-runner-cleanup", "github-runner-reuse"' in source


# --------------------------------------------------------------------------
# Cases: the webhook front
# --------------------------------------------------------------------------

DELIVERY_ARN = f"arn:aws:lambda:{REGION}:{ACCOUNT_ID}:function:github-runner-webhook:delivery"
WEBHOOK_ARN = f"arn:aws:lambda:{REGION}:{ACCOUNT_ID}:function:github-runner-webhook"


def invoked_as(arn):
    """A Lambda context whose invoked_function_arn is `arn`."""
    return types.SimpleNamespace(invoked_function_arn=arn, get_remaining_time_in_millis=lambda: 30000)


def front(lambda_client=None, secret="testsecret"):
    return load_lambda(FRONT_SRC, FakeEC2(), FakeSSM(), lambda_client=lambda_client or FakeLambdaClient(),
                       env={"WEBHOOK_SECRET": secret, "DELIVERY_TARGET": DELIVERY_ARN})


def github_delivery(payload, secret="testsecret", signature=None, delivery_id="d-1"):
    """An API Gateway (payload format 1.0) event carrying one signed GitHub delivery."""
    body = json.dumps(payload)
    digest = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return {"body": body, "isBase64Encoded": False, "requestContext": {"stage": "$default"},
            "headers": {"X-Hub-Signature-256": f"sha256={digest}" if signature is None else signature,
                        "X-GitHub-Delivery": delivery_id, "X-GitHub-Event": "workflow_job"}}


def forwarded_to_webhook(client):
    """The one event the front handed the webhook, as the webhook receives it."""
    (call,) = client.calls
    return json.loads(call["Payload"])


def tf_block(text, kind, name):
    return re.search(r'^resource "' + kind + r'" "' + name + r'" \{\n.*?^\}', text, re.M | re.S).group()


def case_the_front_refuses_deliveries_without_a_valid_signature():
    payload = {"action": "queued", "workflow_job": {"labels": ["self-hosted", "Linux", "ARM64"]}}
    signed = github_delivery(payload)
    unsigned = dict(signed, headers={"X-GitHub-Delivery": "d-1", "X-GitHub-Event": "workflow_job"})
    tampered = dict(signed, body=json.dumps({**payload, "launch_count": 4}))
    for label, event, secret in [
        ("unsigned", unsigned, "testsecret"),
        ("signed with another secret", github_delivery(payload, secret="not-the-secret"), "testsecret"),
        ("not a sha256 signature", github_delivery(payload, signature="sha1=abc"), "testsecret"),
        ("body changed after signing", tampered, "testsecret"),
        ("no secret configured", github_delivery(payload, secret=""), ""),
    ]:
        client = FakeLambdaClient()
        result = front(client, secret=secret)["handler"](event, None)
        assert result == {"statusCode": 401, "body": "Invalid signature"}, (label, result)
        assert client.calls == [], (label, client.calls)


def case_the_front_forwards_only_the_fields_the_webhook_reads():
    """Trust flags a direct invoke may carry never leave the front, at top level or in the job."""
    payload = {"action": "queued", "launch_count": 4, "claim_only": True, "queued_jobs": 9,
               "repository": {"full_name": "ejc3/fcvm"}, "sender": {"login": "someone"},
               "workflow_job": {"id": 103754892298, "run_id": 34768946845,
                                "labels": ["self-hosted", "Linux", "arm64"],
                                "created_at": "2026-09-13T16:33:46Z", "runner_id": None,
                                "runner_name": None, "steps": [{"name": "Checkout"}],
                                "launch_count": 4, "claim_only": True}}
    client = FakeLambdaClient()
    result = front(client)["handler"](github_delivery(payload, delivery_id="abc-123"), None)
    assert result == {"statusCode": 202, "body": "Forwarded queued to the runner webhook"}, result
    (call,) = client.calls
    assert call["FunctionName"] == DELIVERY_ARN and call["InvocationType"] == "Event", call
    event = json.loads(call["Payload"])
    assert sorted(event) == ["body", "delivery", "headers"] and event["headers"] == {}, event
    assert event["delivery"]["id"] == "abc-123", event
    assert json.loads(event["body"]) == {"action": "queued", "workflow_job": {
        "id": 103754892298, "run_id": 34768946845, "labels": ["self-hosted", "Linux", "arm64"],
        "created_at": "2026-09-13T16:33:46Z", "runner_id": None, "runner_name": None}}, event


def case_the_front_answers_other_actions_itself_and_reports_a_failed_hand_off():
    client = FakeLambdaClient()
    ignored = front(client)["handler"](github_delivery({"action": "in_progress", "workflow_job": {}}), None)
    assert ignored == {"statusCode": 200, "body": "Ignoring action: in_progress"}, ignored
    assert client.calls == [], client.calls
    queued = github_delivery({"action": "queued", "workflow_job": {"labels": ["ARM64"]}})
    failed = front(FakeLambdaClient(error=OSError("Lambda unavailable")))["handler"](queued, None)
    assert failed == {"statusCode": 503, "body": "Delivery not queued"}, failed
    completed = FakeLambdaClient()
    front(completed)["handler"](github_delivery(json.loads(completed_event()["body"])), None)
    assert json.loads(forwarded_to_webhook(completed)["body"]) == json.loads(completed_event()["body"])


def case_a_forwarded_delivery_gets_no_trust_whatever_it_carries():
    """The alias it arrived through decides, so a forwarded body cannot set launch_count or claim_only."""
    body = json.dumps({"action": "queued", "launch_count": 4, "claim_only": True,
                       "workflow_job": {"labels": ["self-hosted", "Linux", "ARM64"],
                                        "created_at": NOW.isoformat()}})
    ec2 = FakeEC2([])
    forwarded = webhook(ec2)["handler"]({"body": body, "headers": {}}, invoked_as(DELIVERY_ARN))
    assert forwarded["body"].startswith("Launched 1 arm64 runner(s)"), forwarded
    assert len(launched_types(ec2)) == 1, launched_types(ec2)
    # The same event through the unqualified function is the controller's own request.
    trusted = webhook(FakeEC2([]))["handler"]({"body": body, "headers": {}}, invoked_as(WEBHOOK_ARN))
    assert trusted["body"] == "No warm arm64 host left to claim", trusted
    # And a real signed delivery carried by the front launches exactly one runner.
    client = FakeLambdaClient()
    front(client)["handler"](github_delivery(json.loads(body)), None)
    ec2 = FakeEC2([])
    carried = webhook(ec2)["handler"](forwarded_to_webhook(client), invoked_as(DELIVERY_ARN))
    assert carried["body"].startswith("Launched 1 arm64 runner(s)"), carried
    assert len(launched_types(ec2)) == 1, launched_types(ec2)


def case_a_late_forwarded_job_the_queue_scan_already_counted_launches_nothing():
    def scanned(seconds_ago):
        return FakeDynamoDB([{"InstanceArn": {"S": "queue-scan#arm64"},
                              "ScanStartedAt": {"N": f"{NOW_EPOCH - seconds_ago:.3f}"},
                              "QueuedJobs": {"N": "1"}}])

    def queued(created_seconds_ago):
        return {"body": json.dumps({"action": "queued", "workflow_job": {
            "labels": ["self-hosted", "Linux", "arm64"],
            "created_at": (NOW - timedelta(seconds=created_seconds_ago)).isoformat()}}), "headers": {}}

    ec2 = FakeEC2([])
    counted = webhook(ec2, dynamodb=scanned(30))["handler"](queued(60), invoked_as(DELIVERY_ARN))
    assert counted["body"].endswith("already counted this job"), counted
    assert launched_types(ec2) == [], launched_types(ec2)
    for label, dynamodb, age, context in [
        ("queued after the scan began", scanned(30), 10, invoked_as(DELIVERY_ARN)),
        ("no scan recorded", FakeDynamoDB(), 60, invoked_as(DELIVERY_ARN)),
        ("not forwarded", scanned(30), 60, invoked_as(WEBHOOK_ARN)),
    ]:
        ec2 = FakeEC2([])
        result = webhook(ec2, dynamodb=dynamodb)["handler"](queued(age), context)
        assert result["body"].startswith("Launched 1 arm64 runner(s)"), (label, result)


def case_only_a_complete_queue_scan_records_what_this_poll_asked_for():
    def scans(budget=None, lambda_client=None):
        dynamodb = FakeDynamoDB()
        github = FakeGitHub(runs=[run(8001, "in_progress")], jobs={8001: [job("queued", "arm64")]})
        module = cleanup(FakeEC2(), github, lambda_client=lambda_client, dynamodb=dynamodb)
        if budget is not None:
            module["QUEUE_SCAN_TIME_BUDGET_SECONDS"] = budget
        with contextlib.redirect_stdout(io.StringIO()):
            module["handler"]({}, None)
        return {key: item for key, item in dynamodb.items.items() if key.startswith("queue-scan#")}

    def recorded(arch, count):
        return {"InstanceArn": {"S": f"queue-scan#{arch}"},
                "ScanStartedAt": {"N": f"{NOW.timestamp():.3f}"}, "QueuedJobs": {"N": str(count)}}

    assert scans() == {"queue-scan#arm64": recorded("arm64", 1),
                       "queue-scan#x86_64": recorded("x86_64", 0)}, scans()
    assert scans(budget=-1) == {}, scans(budget=-1)
    # An arm64 request the webhook never received covers nothing.
    refused = scans(lambda_client=FakeLambdaClient(error=OSError("Lambda unavailable")))
    assert refused == {"queue-scan#x86_64": recorded("x86_64", 0)}, refused


def case_a_completed_delivery_that_waited_past_its_window_is_not_handed_on():
    client = FakeLambdaClient()
    late = webhook(FakeEC2(), lambda_client=client)["handler"](
        completed_event(completed_seconds_ago=91), invoked_as(DELIVERY_ARN))
    assert late == {"statusCode": 200, "body": f"Not reusing runner-{WARM}: its reuse window has closed"}, late
    assert client.calls == [], client.calls


def case_the_front_is_wired_to_the_webhook_delivery_alias():
    front_tf, source = FRONT_FILE.read_text(), TF_FILE.read_text()
    function = tf_block(front_tf, "aws_lambda_function", "runner_webhook_front")
    for pattern in (r'function_name\s*=\s*"github-runner-webhook-front"',
                    r'filename\s*=\s*data\.archive_file\.runner_webhook_front\.output_path',
                    r'reserved_concurrent_executions = 100\n',
                    r'WEBHOOK_SECRET\s*=\s*random_password\.github_webhook\[0\]\.result',
                    r'DELIVERY_TARGET\s*=\s*aws_lambda_alias\.runner_webhook_delivery\[0\]\.arn'):
        assert re.search(pattern, function), (pattern, function)
    permission = tf_block(front_tf, "aws_lambda_permission", "runner_webhook_front")
    for pattern in (r'function_name\s*=\s*aws_lambda_function\.runner_webhook_front\[0\]\.function_name',
                    r'principal\s*=\s*"apigateway\.amazonaws\.com"',
                    r'source_arn\s*=\s*"\$\{aws_apigatewayv2_api\.runner_webhook\[0\]\.execution_arn\}/\*/\*"'):
        assert re.search(pattern, permission), (pattern, permission)
    alias = tf_block(front_tf, "aws_lambda_alias", "runner_webhook_delivery")
    assert re.search(r'name\s*=\s*"delivery"\n', alias), alias
    assert re.search(r'function_version\s*=\s*"\$LATEST"', alias), alias
    assert re.search(r'function_name\s*=\s*aws_lambda_function\.runner_webhook\[0\]\.function_name', alias), alias
    assert webhook(FakeEC2())["DELIVERY_ALIAS"] == "delivery"
    for text, name, qualified in ((front_tf, "runner_webhook_delivery", True), (source, "runner_webhook", False)):
        queue = tf_block(text, "aws_lambda_function_event_invoke_config", name)
        assert re.search(r'maximum_retry_attempts\s*=\s*0\n', queue), queue
        assert re.search(r'maximum_event_age_in_seconds\s*=\s*300\n', queue), queue
        has_qualifier = bool(re.search(r'qualifier\s*=\s*aws_lambda_alias\.runner_webhook_delivery\[0\]\.name', queue))
        assert has_qualifier == qualified, queue
    assert re.search(r'reserved_concurrent_executions = 1\n', tf_block(source, "aws_lambda_function", "runner_webhook"))


PINNED_BLOCKS = {
    ("aws_apigatewayv2_api", "runner_webhook"): '''resource "aws_apigatewayv2_api" "runner_webhook" {
  count         = var.enable_github_runner ? 1 : 0
  name          = "github-runner-webhook"
  protocol_type = "HTTP"
}''',
    ("aws_apigatewayv2_stage", "runner_webhook"): '''resource "aws_apigatewayv2_stage" "runner_webhook" {
  count       = var.enable_github_runner ? 1 : 0
  api_id      = aws_apigatewayv2_api.runner_webhook[0].id
  name        = "$default"
  auto_deploy = true
}''',
    ("aws_apigatewayv2_route", "runner_webhook"): '''resource "aws_apigatewayv2_route" "runner_webhook" {
  count     = var.enable_github_runner ? 1 : 0
  api_id    = aws_apigatewayv2_api.runner_webhook[0].id
  route_key = "POST /webhook"
  target    = "integrations/${aws_apigatewayv2_integration.runner_webhook[0].id}"
}''',
    ("random_password", "github_webhook"): '''resource "random_password" "github_webhook" {
  count = var.enable_github_runner ? 1 : 0

  # Alphanumeric on purpose. An HMAC-SHA256 key gains nothing from punctuation, and the
  # value passes through a Lambda environment variable, a JSON API body and whatever
  # someone eventually pastes into a shell to debug it. 64 chars is ~380 bits.
  length  = 64
  special = false
}''',
    ("github_repository_webhook", "runner"): '''resource "github_repository_webhook" "runner" {
  count      = var.enable_github_runner ? 1 : 0
  repository = "fcvm"
  events     = ["workflow_job"]
  active     = true

  configuration {
    url          = "${aws_apigatewayv2_api.runner_webhook[0].api_endpoint}/webhook"
    content_type = "json"
    insecure_ssl = false
    secret       = random_password.github_webhook[0].result
  }

  # Only the API Gateway is referenced above, so without this the hook could be created
  # before the Lambda behind that route exists. Ordering it after the function means
  # GitHub is never pointed at a live URL with nothing to answer it, and it fixes the
  # direction of a rotation window: Lambda takes the new secret first, GitHub second.
  #
  # Rotation (`terraform apply -replace='random_password.github_webhook[0]'`) changes both
  # halves in one apply, but not atomically -- for the seconds between the two API calls
  # GitHub still signs with the old value and deliveries 401. That is the fail-closed
  # direction and the five-minute cleanup poll picks up anything missed, so it is fine.
  depends_on = [aws_lambda_function.runner_webhook]
}''',
}


def case_the_github_webhook_its_url_and_its_secret_are_untouched():
    """The hook, the API behind its URL, and the secret it signs with stay byte for byte as they were."""
    source = TF_FILE.read_text()
    for (kind, name), pinned in PINNED_BLOCKS.items():
        assert tf_block(source, kind, name) == pinned, (kind, name, tf_block(source, kind, name))


def case_api_gateway_sends_deliveries_to_the_front():
    integration = tf_block(TF_FILE.read_text(), "aws_apigatewayv2_integration", "runner_webhook")
    for pattern in (r'integration_type\s*=\s*"AWS_PROXY"',
                    r'integration_uri\s*=\s*aws_lambda_function\.runner_webhook_front\[0\]\.invoke_arn\n',
                    r'integration_method\s*=\s*"POST"',
                    r'depends_on = \[aws_lambda_permission\.runner_webhook_front\]'):
        assert re.search(pattern, integration), (pattern, integration)
    assert "runner_webhook[0].invoke_arn" not in integration, integration


def case_api_gateway_cannot_invoke_the_webhook_itself():
    """Only the front answers API Gateway; the webhook is reachable by IAM-authed invokes alone."""
    for path in (TF_FILE, FRONT_FILE):
        permissions = re.findall(r'^resource "aws_lambda_permission" "[^"]+" \{\n.*?^\}',
                                 path.read_text(), re.M | re.S)
        for permission in permissions:
            if "apigateway.amazonaws.com" in permission:
                assert "aws_lambda_function.runner_webhook_front[0].function_name" in permission, \
                    (path.name, permission)
    assert not re.search(r'^resource "aws_lambda_permission" "runner_webhook" \{', TF_FILE.read_text(), re.M)


# --------------------------------------------------------------------------
# Cases: the poll's demand, less what will absorb it
# --------------------------------------------------------------------------

def poll_request(queued_jobs, arch="arm64"):
    """The cleanup poll's direct invoke: its whole queued demand for one architecture."""
    labels = ["self-hosted", "Linux", "X64" if arch == "x86_64" else "ARM64"]
    return {"body": json.dumps({"action": "queued", "workflow_job": {"labels": labels},
                                "queued_jobs": queued_jobs,
                                "launch_count": min(queued_jobs, 4)}),
            "headers": {}}


def case_a_queued_job_whose_runner_is_booting_gets_no_second_host():
    """The double launch: the poll counted the job its own launch is booting for."""
    ec2 = FakeEC2([instance("i-booting", "c7gd.metal", "pending", 5, arch="arm64")])
    result = webhook(ec2)["handler"](poll_request(1), None)
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "1 starting or idle arm64 runner(s) already cover the 1 queued job(s)", result


def case_two_queued_jobs_with_one_booting_runner_get_one_launch():
    ec2 = FakeEC2([instance("i-booting", "c7gd.metal", "running", 5, arch="arm64")])
    result = webhook(ec2)["handler"](poll_request(2), None)
    assert len(launched_types(ec2)) == 1, launched_types(ec2)
    assert result["body"].startswith("Launched 1 arm64 runner(s)"), result


def case_an_idle_runner_absorbs_one_queued_job():
    for queued, launches in ((1, 0), (2, 1)):
        ec2 = FakeEC2([instance("i-idle", "c7gd.metal", "running", 60, arch="arm64")])
        github = FakeGitHub(runners=[{"id": 5, "name": "runner-i-idle", "status": "online", "busy": False}])
        webhook(ec2, github=github)["handler"](poll_request(queued), None)
        assert len(launched_types(ec2)) == launches, (queued, launched_types(ec2))


def case_a_starting_host_past_its_timeout_no_longer_absorbs():
    """A launch pending past BOOT_GRACE_MINUTES, or a claim older than CLAIM_GRACE_MINUTES, covers nothing."""
    ec2 = FakeEC2([instance("i-stalled", "c7gd.metal", "pending", 16, arch="arm64")])
    webhook(ec2)["handler"](poll_request(1), None)
    assert len(launched_types(ec2)) == 1, launched_types(ec2)
    for claimed_minutes_ago, launches in ((1, 0), (6, 1)):
        ec2 = FakeEC2([stream_host()])
        dynamodb = FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 60,
                                            claimed_at=NOW_EPOCH - claimed_minutes_ago * 60)])
        webhook(ec2, dynamodb=dynamodb)["handler"](poll_request(1), None)
        assert len(launched_types(ec2)) == launches, (claimed_minutes_ago, launched_types(ec2))


def case_a_waiting_warm_host_is_claimed_for_the_poll_not_subtracted():
    """Subtracted, it would never be claimed and would power off while its job waited a poll."""
    ec2, ssm = FakeEC2([stream_host()]), FakeSSM()
    dynamodb = FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 100)])
    result = webhook(ec2, ssm=ssm, dynamodb=dynamodb)["handler"](poll_request(1), None)
    assert result["body"] == f"Reused 1 warm arm64 host(s): {WARM}", result
    assert launched_types(ec2) == [], launched_types(ec2)


def case_a_single_delivery_is_not_cut_by_runners_booting_for_other_jobs():
    """One queued delivery says nothing about which job a booting runner is for."""
    ec2 = FakeEC2([instance("i-booting", "c7gd.metal", "pending", 5, arch="arm64")])
    result = webhook(ec2)["handler"](queued_event(), invoked_as(DELIVERY_ARN))
    assert len(launched_types(ec2)) == 1, (result, launched_types(ec2))


def case_a_queued_job_claims_a_warm_host_before_launching_metal():
    ssm, ec2 = FakeSSM(), FakeEC2([stream_host()])
    dynamodb = FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 100)])
    result = webhook(ec2, ssm=ssm, dynamodb=dynamodb)["handler"](queued_event(), None)
    assert result["body"] == f"Reused 1 warm arm64 host(s): {WARM}", result
    assert not ec2.ops("run_instances"), ec2.calls
    assert bootstrap_names(ssm) == [f"/github-runner/bootstrap/{WARM}"], ssm.puts
    assert stream_item(dynamodb)["ClaimedAt"] == {"N": str(NOW_EPOCH)}


def case_two_queued_jobs_cannot_both_claim_one_warm_host():
    """One token per host: the job that loses the host launches instead.

    In turn, the second event reads the claim and counts the host as starting.
    Concurrently, both read the host as available, and the conditional write
    gives it to exactly one of them.
    """
    dynamodb = FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 100)])
    ec2 = FakeEC2([stream_host()])
    first_ssm, second_ssm = FakeSSM(), FakeSSM()
    first = webhook(ec2, ssm=first_ssm, dynamodb=dynamodb)["handler"](queued_event(), None)
    second = webhook(ec2, ssm=second_ssm, dynamodb=dynamodb)["handler"](queued_event(), None)
    assert first["body"] == f"Reused 1 warm arm64 host(s): {WARM}", first
    assert second["body"].startswith("Launched 1 arm64 runner(s)"), second
    assert bootstrap_names(first_ssm) + bootstrap_names(second_ssm) == [
        f"/github-runner/bootstrap/{WARM}", "/github-runner/bootstrap/i-new-c7gd.metal"]

    dynamodb = FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 100)])

    def rival_claims_first(fake, kw):
        fake.items[instance_arn(WARM)]["ClaimedAt"] = {"N": str(NOW_EPOCH)}

    dynamodb.before_update = rival_claims_first
    ssm = FakeSSM()
    result = webhook(FakeEC2([stream_host()]), ssm=ssm, dynamodb=dynamodb)["handler"](
        queued_event(), None)
    assert result["body"].startswith("Launched 1 arm64 runner(s)"), result
    assert f"/github-runner/bootstrap/{WARM}" not in bootstrap_names(ssm), ssm.puts


def case_a_warm_host_whose_window_is_closing_gets_no_token():
    """Too little window left to be sure the host is still waiting: launch instead."""
    def window_closes(fake, kw):
        fake.items[instance_arn(WARM)]["AvailableUntil"] = {"N": str(NOW_EPOCH + 10)}

    for label, item, hook in [
        ("closing when read", stream_row(available_until=NOW_EPOCH + 29), None),
        ("closed by the time of the claim", stream_row(available_until=NOW_EPOCH + 100), window_closes),
    ]:
        dynamodb = FakeDynamoDB([item], before_update=hook)
        ssm = FakeSSM()
        result = webhook(FakeEC2([stream_host()]), ssm=ssm, dynamodb=dynamodb)["handler"](
            queued_event(), None)
        assert result["body"].startswith("Launched 1 arm64 runner(s)"), (label, result)
        assert f"/github-runner/bootstrap/{WARM}" not in bootstrap_names(ssm), (label, ssm.puts)
        assert "ClaimedAt" not in stream_item(dynamodb), (label, stream_item(dynamodb))
    module = webhook(FakeEC2(), dynamodb=FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 29)]))
    assert module["claim_host"](WARM, NOW_EPOCH) is False


def case_a_claimed_warm_host_counts_as_starting_until_its_grace_ends():
    for claimed_minutes_ago, counted in ((1, 1), (6, 0)):
        dynamodb = FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 60,
                                            claimed_at=NOW_EPOCH - claimed_minutes_ago * 60)])
        capacity = webhook(FakeEC2([stream_host()]), dynamodb=dynamodb)["get_capacity"]("arm64")
        assert capacity["counted"] == counted, (claimed_minutes_ago, capacity)
        assert capacity["available"] == [], (claimed_minutes_ago, capacity)


def case_the_cleanup_retry_prefers_warm_hosts_too():
    """The poll's direct invoke runs the same handler: warm hosts first, then launches."""
    ssm, ec2 = FakeSSM(), FakeEC2([stream_host()])
    dynamodb = FakeDynamoDB([stream_row(available_until=NOW_EPOCH + 100)])
    result = webhook(ec2, ssm=ssm, dynamodb=dynamodb)["handler"](queued_event(launch_count=2), None)
    assert result["body"] == (f"Reused 1 warm arm64 host(s): {WARM}; "
                              "Launched 1 arm64 runner(s) (c7gd.metal): i-new-c7gd.metal"), result
    assert bootstrap_names(ssm) == [f"/github-runner/bootstrap/{WARM}",
                                    "/github-runner/bootstrap/i-new-c7gd.metal"], ssm.puts


def case_a_signed_completed_delivery_is_handed_on_and_in_progress_is_still_ignored():
    import hmac as hmac_mod
    import hashlib
    secret = "testsecret"

    def signed(body, signature=None):
        digest = hmac_mod.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        return {"body": body, "requestContext": {},
                "headers": {"X-Hub-Signature-256": signature or f"sha256={digest}"}}

    front = FakeLambdaClient()
    module = webhook(FakeEC2([stream_host()]), env={"WEBHOOK_SECRET": secret}, lambda_client=front)
    forged = module["handler"](signed(completed_event()["body"], signature="sha256=00"), None)
    assert forged["statusCode"] == 401 and front.calls == [], (forged, front.calls)
    accepted = module["handler"](signed(completed_event()["body"]), None)
    assert accepted["statusCode"] == 202 and len(front.calls) == 1, (accepted, front.calls)
    progress = json.dumps({"action": "in_progress", "workflow_job": {"labels": ["ARM64"]}})
    assert module["handler"](signed(progress), None)["body"] == "Ignoring action: in_progress"
    assert len(front.calls) == 1, front.calls


def case_only_user_data_that_registers_again_is_tagged_for_reuse():
    for ssm, protocol in ((FakeSSM(user_data=STREAM_SSM_USER_DATA), "ddb-v2"), (FakeSSM(), "ddb-v1")):
        ec2 = FakeEC2()
        webhook(ec2, ssm=ssm)["launch_runner"]("arm64")
        tags = {t["Key"]: t["Value"]
                for t in ec2.ops("run_instances")[0]["TagSpecifications"][0]["Tags"]}
        assert tags["RunnerRegistrationProtocol"] == protocol, (protocol, tags)


def case_the_reuse_window_closes_before_the_host_stops_waiting():
    """The controller's timing against the host's, each read from its own source."""
    source = TF_FILE.read_text()
    script = source.split('runner_user_data = <<-EOF\n', 1)[1].split('\nEOF\n', 1)[0] + '\n'
    host_wait = int(re.search(r'^BOOTSTRAP_DEADLINE=\$\(\(SECONDS \+ (\d+)\)\)$', script, re.M).group(1))
    poll_seconds = int(re.search(r'^  sleep (\d+)$', script, re.M).group(1))
    hook, reaper = webhook(FakeEC2()), cleanup(FakeEC2(), FakeGitHub())
    latest_write = hook["REUSE_WINDOW_SECONDS"] - hook["CLAIM_MARGIN_SECONDS"]
    assert latest_write + poll_seconds < host_wait, (latest_write, poll_seconds, host_wait)
    assert hook["MAX_REUSE_AGE_HOURS"] == reaper["MAX_INSTANCE_AGE_HOURS"]
    assert hook["STREAM_PROTOCOL"] in reaper["REGISTRATION_PROTOCOLS"]
    wire = base64.b64encode(gzip.compress(script.encode())).decode()
    assert hook["user_data_protocol"](wire) == (True, True, True)


def case_the_shipped_user_data_fits_the_advanced_parameter_tier():
    """SSM holds base64gzip of the script without its whole-line comments."""
    source = TF_FILE.read_text()
    assert 'value = base64gzip(local.runner_user_data_document)' in source
    assert 'if !startswith(trimspace(line), "#") || startswith(line, "#!")' in source
    script = source.split('runner_user_data = <<-EOF\n', 1)[1].split('\nEOF\n', 1)[0] + '\n'
    script = (script.replace("${trimspace(tls_private_key.dev_to_runner.public_key_openssh)}",
                             "ssh-ed25519 " + "x" * 68)
              .replace("${local.runner_registration_table_name}", "github-runner-registration")
              .replace("$${", "${"))
    shipped = "\n".join(line for line in script.split("\n")
                        if not line.strip().startswith("#") or line.startswith("#!"))
    assert shipped.startswith("#!/bin/bash\n") and "\n#!/bin/bash\n" in shipped
    wire = base64.b64encode(gzip.compress(shipped.encode(), compresslevel=6)).decode()
    assert webhook(FakeEC2())["user_data_protocol"](wire) == (True, True, True)
    # Terraform's Go gzip does not produce zlib's bytes; keep a margin for that.
    assert len(wire) <= 8192 - 512, len(wire)


def idle_poll(runners, runs=(), jobs=None, recheck=None, delete_error=False, scan_budget=None):
    """One cleanup poll over one runner inside its lease and under the soft cap."""
    journal = []
    ec2 = FakeEC2([instance("i-idle", "c7gd.metal", "running", 60, arch="arm64",
                            tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})],
                  journal=journal)
    github = FakeGitHub(runners=runners, runs=list(runs), jobs=jobs or {}, recheck=recheck,
                        delete_error=delete_error, journal=journal)
    module = cleanup(ec2, github)
    if scan_budget is not None:
        module["QUEUE_SCAN_TIME_BUDGET_SECONDS"] = scan_budget
    with contextlib.redirect_stdout(io.StringIO()):
        result = module["handler"]({}, None)
    return result, ec2, journal


def case_an_idle_runner_with_nothing_queued_is_deregistered_then_terminated():
    result, ec2, journal = idle_poll([runner_record("i-idle", busy=False)])
    assert result["idle_terminated"] == ["i-idle"], result
    assert terminated_ids(ec2) == ["i-idle"], terminated_ids(ec2)
    assert journal.index("github:DELETE:/actions/runners/77") < journal.index("ec2:terminate:i-idle"), journal


def case_an_idle_runner_waits_while_its_architecture_has_queued_work():
    for queued_arch, survives in (("arm64", True), ("x86_64", False)):
        result, ec2, _ = idle_poll([runner_record("i-idle", busy=False)],
                                   runs=[run(6001, "in_progress")],
                                   jobs={6001: [job("queued", queued_arch)]})
        assert (still_running(ec2) == ["i-idle"]) == survives, (queued_arch, still_running(ec2))


def case_a_refused_deregistration_leaves_the_idle_host_running():
    result, ec2, _ = idle_poll([runner_record("i-idle", busy=False)], delete_error=True)
    assert result["idle_terminated"] == [], result
    assert still_running(ec2) == ["i-idle"], still_running(ec2)


def case_an_idle_runner_that_took_a_job_since_the_snapshot_is_left_alone():
    result, ec2, journal = idle_poll([runner_record("i-idle", busy=False)],
                                     recheck={77: runner_record("i-idle", busy=True)})
    assert still_running(ec2) == ["i-idle"], still_running(ec2)
    assert not any(entry.startswith("github:DELETE:") for entry in journal), journal


def case_an_unfinished_queue_scan_ends_no_idle_runner():
    result, ec2, journal = idle_poll([runner_record("i-idle", busy=False)],
                                     runs=[run(6002, "queued")], jobs={6002: []}, scan_budget=-1)
    assert still_running(ec2) == ["i-idle"], still_running(ec2)
    assert not any(entry.startswith("github:DELETE:") for entry in journal), journal


def case_a_ddb_v2_host_is_judged_by_its_registration_row_like_ddb_v1():
    dynamodb = FakeDynamoDB()
    result, ec2, _, _ = lease_poll(tags={"RunnerRegistrationProtocol": "ddb-v2"},
                                   runners=[runner_record("i-other")], dynamodb=dynamodb)
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert dynamodb.items[instance_arn("i-lease")] == reaping_item()


# --------------------------------------------------------------------------
# Cases: the cleanup Lambda's reaper and queue scan
# --------------------------------------------------------------------------

def cleanup(ec2, github, lambda_client=None, env=None, ssm=None, dynamodb=None):
    return load_lambda(CLEANUP_SRC, ec2, ssm or FakeSSM(), lambda_client or FakeLambdaClient(),
                       github, env, dynamodb=dynamodb)


def bootstrap_fixture(instance_id="i-0123456789abcdef0", expires=None):
    name = f"/github-runner/bootstrap/{instance_id}"
    return ({"Name": name, "Type": "SecureString"}, {
        "Role": "github-runner",
        "InstanceArn": instance_arn(instance_id),
        "CredentialExpiresAt": (expires or NOW - timedelta(minutes=1)).isoformat(),
    })


def case_expired_bootstrap_cleanup_reads_metadata_not_values_or_ec2():
    metadata, tags = bootstrap_fixture()
    ssm = FakeSSM(parameters=[metadata], parameter_tags={metadata["Name"]: tags})
    ec2 = FakeEC2()
    result = cleanup(ec2, FakeGitHub(), ssm=ssm)["cleanup_expired_bootstrap_parameters"](NOW)
    assert result == {"deleted": [metadata["Name"]], "errors": 0, "truncated": False}, result
    assert not any(entry.startswith("ssm:get_parameter:") for entry in ssm.journal), ssm.journal
    assert not ec2.calls, "expired token cleanup must not infer absence from an EC2 lookup"
    assert ssm.metadata_calls == [{"ParameterFilters": [{"Key": "Name", "Option": "BeginsWith",
        "Values": ["/github-runner/bootstrap/"]}], "MaxResults": 50}], ssm.metadata_calls


def case_bootstrap_cleanup_preserves_live_credentials_and_canaries():
    metadata, tags = bootstrap_fixture(expires=NOW + timedelta(minutes=20))
    canary = {"Name": "/github-runner/bootstrap/security-canary-20260908-first", "Type": "SecureString"}
    other = {"Name": "/github-runner/pat", "Type": "SecureString"}
    ssm = FakeSSM(parameters=[metadata, canary, other], parameter_tags={metadata["Name"]: tags})
    result = cleanup(FakeEC2(), FakeGitHub(), ssm=ssm)["cleanup_expired_bootstrap_parameters"](NOW)
    assert result["deleted"] == [] and not ssm.deletes, result
    assert ssm.tag_calls == [{"ResourceType": "Parameter", "ResourceId": metadata["Name"]}], ssm.tag_calls


def case_bootstrap_cleanup_requires_complete_matching_provenance():
    for modification in (
        {"Role": "other"}, {"InstanceArn": instance_arn("i-fedcba98765432100")},
        {"CredentialExpiresAt": ""}, {"CredentialExpiresAt": "not-a-time"},
        {"CredentialExpiresAt": (NOW - timedelta(minutes=1)).replace(tzinfo=None).isoformat()},
    ):
        metadata, tags = bootstrap_fixture()
        tags.update(modification)
        ssm = FakeSSM(parameters=[metadata], parameter_tags={metadata["Name"]: tags})
        result = cleanup(FakeEC2(), FakeGitHub(), ssm=ssm)["cleanup_expired_bootstrap_parameters"](NOW)
        assert not ssm.deletes and not result["deleted"], (modification, result)
    metadata, tags = bootstrap_fixture()
    metadata["Type"] = "String"
    ssm = FakeSSM(parameters=[metadata], parameter_tags={metadata["Name"]: tags})
    assert not cleanup(FakeEC2(), FakeGitHub(), ssm=ssm)["cleanup_expired_bootstrap_parameters"](NOW)["deleted"]
    assert not ssm.tag_calls


def case_bootstrap_cleanup_failure_holds_only_that_parameter_and_redacts_errors():
    first, first_tags = bootstrap_fixture()
    second, second_tags = bootstrap_fixture("i-0123456789abcdef1")
    for failure in ("tag_errors", "delete_errors"):
        ssm = FakeSSM(parameters=[first, second],
            parameter_tags={first["Name"]: first_tags, second["Name"]: second_tags},
            **{failure: {first["Name"]: OSError("do-not-print-credential")}})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = cleanup(FakeEC2(), FakeGitHub(), ssm=ssm)["cleanup_expired_bootstrap_parameters"](NOW)
        assert result["deleted"] == [second["Name"]] and result["errors"] == 1, result
        assert "do-not-print-credential" not in output.getvalue(), output.getvalue()


def case_bootstrap_cleanup_absent_after_bootstrap_delete_is_not_an_error():
    metadata, tags = bootstrap_fixture()
    ssm = FakeSSM(parameters=[metadata], parameter_tags={metadata["Name"]: tags},
                  delete_errors={metadata["Name"]: FakeClientError("ParameterNotFound")})
    result = cleanup(FakeEC2(), FakeGitHub(), ssm=ssm)["cleanup_expired_bootstrap_parameters"](NOW)
    assert result == {"deleted": [], "errors": 0, "truncated": False}, result


def case_bootstrap_cleanup_is_bounded_by_pages_and_short_client_timeouts():
    ssm = FakeSSM(metadata_pages=[{"Parameters": [], "NextToken": "more"}])
    module = cleanup(FakeEC2(), FakeGitHub(), ssm=ssm)
    result = module["cleanup_expired_bootstrap_parameters"](NOW)
    assert len(ssm.metadata_calls) == 2 and result["truncated"] is True, result
    assert ssm.metadata_calls[1]["NextToken"] == "more", ssm.metadata_calls
    options = [kw["config"] for service, kw in module["_test_client_options"]
               if service == "ssm" and "config" in kw and kw["config"].connect_timeout == 2]
    assert len(options) == 1 and options[0].read_timeout == 2
    assert options[0].retries == {"total_max_attempts": 1}, options


def case_held_leases_are_emitted_as_a_metric():
    # Issue #48: the held count and the longest unobserved time reach CloudWatch as EMF every poll, and an alarm reads them.
    src = CLEANUP_SRC
    assert "'Name': 'HeldLeases'" in src and "'Name': 'HeldLeaseMaxUnobservedMinutes'" in src
    body = src.split("def hold(instance, instance_id, github_silent=False):")[1]
    calls = re.findall(r"hold\(instance, instance_id(?:, github_silent=(?:True|\([^)]*\)))?\)", body)
    assert len(calls) == 8, calls
    assert "held.append(instance_id)" not in body.split("held.append(instance_id)", 1)[1].split("return {'terminated'")[0]
    # Only the two holds that come from GitHub's silence feed the outage timer (a missing row or a failed write must not).
    silent = [c for c in calls if "github_silent=" in c]
    assert silent == ["hold(instance, instance_id, github_silent=True)", "hold(instance, instance_id, github_silent=(fresh_verdict == HOLD))"], silent
    # Emitted right after the lease sweep, before the optional phases.
    assert src.index("'event': 'runner_lease_holds'") < src.index("# Phase 2: runners whose current job"), "emit before Phase 2"
    tf = (Path(__file__).resolve().parent.parent / "cost-alerts.tf").read_text()
    block = tf.split('resource "aws_cloudwatch_metric_alarm" "runner_leases_held"', 1)[1].split("\n}\n", 1)[0]
    assert 'metric_name         = "HeldLeaseMaxUnobservedMinutes"' in block and "threshold           = 60" in block, block

def case_too_many_runners_alarms_only_above_the_launchers_ceiling():
    # A busy pool of one-job runners holds cap plus LAUNCH_HEADROOM instances while replacements
    # boot, so an alarm at the caps' sum fired for hours under ordinary load (2026-12-13: 13 to 16
    # LiveRunners, every instance registered and busy). The alarm and the launcher must share one
    # headroom value, and the alarm must sit at the launcher's ceiling.
    root = Path(__file__).resolve().parent.parent
    autoscale = (root / "runner-autoscale.tf").read_text()
    assert re.search(r"^  runner_launch_headroom = \d+$", autoscale, re.M), "no local.runner_launch_headroom"
    assert "LAUNCH_HEADROOM = int(os.environ.get('LAUNCH_HEADROOM'" in WEBHOOK_SRC, "the webhook Lambda does not read LAUNCH_HEADROOM from its environment"
    assert re.search(r"LAUNCH_HEADROOM\s+= tostring\(local\.runner_launch_headroom\)", autoscale), "the webhook Lambda is not given local.runner_launch_headroom"
    tf = (root / "cost-alerts.tf").read_text()
    block = tf.split('resource "aws_cloudwatch_metric_alarm" "too_many_runners"', 1)[1].split("\n}\n", 1)[0]
    threshold = re.search(r"^\s*threshold\s*=\s*(.+)$", block, re.M).group(1)
    assert threshold.strip() == "sum(values(local.runner_max_by_arch)) + length(local.runner_max_by_arch) * local.runner_launch_headroom", threshold


def case_every_sweep_client_is_bounded():
    # Issue #47: a stalled call must cost a known few seconds, not the SDK's minute-long defaults.
    module = cleanup(FakeEC2(), FakeGitHub())
    seen = {}
    for service, kw in module["_test_client_options"]:
        cfg = kw.get("config")
        seen.setdefault(service, []).append(cfg)
    for service in ("ec2", "ssm", "lambda", "dynamodb"):
        assert seen.get(service), f"no {service} client built"
        for cfg in seen[service]:
            assert cfg is not None, f"a {service} client has no bounded config"
            assert cfg.connect_timeout <= 3 and cfg.read_timeout <= 8, (service, vars(cfg))
            assert cfg.retries.get("total_max_attempts", 99) <= 2, (service, cfg.retries)


def case_bootstrap_cleanup_time_budget_prevents_late_deletion():
    metadata, tags = bootstrap_fixture()
    ssm = FakeSSM(parameters=[metadata], parameter_tags={metadata["Name"]: tags})
    module = cleanup(FakeEC2(), FakeGitHub(), ssm=ssm)
    ticks = iter([0, 0, 0, 11])  # expires while reading the tags, before DeleteParameter
    module["time"] = types.SimpleNamespace(monotonic=lambda: next(ticks))
    result = module["cleanup_expired_bootstrap_parameters"](NOW)
    assert not ssm.deletes and result["truncated"] is True, result


def case_bootstrap_cleanup_cannot_run_without_exact_account_context():
    ssm = FakeSSM()
    module = cleanup(FakeEC2(), FakeGitHub(), ssm=ssm, env={"RUNNER_ACCOUNT_ID": ""})
    result = module["cleanup_expired_bootstrap_parameters"](NOW)
    assert result["errors"] == 1 and not ssm.metadata_calls and not ssm.deletes, result


def case_bootstrap_cleanup_never_precedes_any_instance_hard_ceiling():
    journal = []
    ec2 = FakeEC2([
        instance("i-aged-first", "c5d.metal", "running", 14 * 60),
        instance("i-aged-second", "c5d.metal", "running", 14 * 60),
    ], journal=journal)
    ssm = FakeSSM(journal=journal, metadata_error=OSError("metadata unavailable"))
    invoker = FakeLambdaClient()
    module = cleanup(ec2, FakeGitHub(journal=journal), lambda_client=invoker, ssm=ssm)
    result = module["handler"]({}, None)
    scan = journal.index("ssm:describe_parameters")
    assert journal.index("ec2:terminate:i-aged-first") < scan
    assert journal.index("ec2:terminate:i-aged-second") < scan
    assert journal.index("ssm:get_parameter:/github-runner/pat") > scan
    assert result["bootstrap_cleanup"]["errors"] == 1 and set(result["terminated"]) == {"i-aged-first", "i-aged-second"}
    assert any("/actions/runs?status=queued" in event for event in journal), journal


def case_stalled_launch_is_tagged_then_terminated():
    """The tag has to land before the terminate, or the reason is lost."""
    ec2 = FakeEC2([instance("i-stuck", "c5d.metal", "pending", 30)])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = cleanup(ec2, FakeGitHub())["handler"]({}, None)
    assert result["stalled_launches"] == ["i-stuck"], result
    assert termination_events(buf.getvalue()) == [{
        "event": "runner_termination_accepted", "instance_id": "i-stuck", "region": REGION, "reason": "stalled-launch",
    }]
    ops = [op for op, _ in ec2.calls if op in ("create_tags", "terminate_instances")]
    assert ops == ["create_tags", "terminate_instances"], ops
    tags = {t["Key"]: t["Value"] for t in ec2.ops("create_tags")[0]["Tags"]}
    assert tags["CapacityFailedAt"] == NOW.isoformat(), tags


def case_young_pending_launch_is_left_alone():
    ec2 = FakeEC2([instance("i-booting", "c5d.metal", "pending", 5)])
    result = cleanup(ec2, FakeGitHub())["handler"]({}, None)
    assert result["stalled_launches"] == [], result
    assert ec2.ops("terminate_instances") == []


# --------------------------------------------------------------------------
# Cases: the age policy - drain at the soft cap, hard ceiling above it
# --------------------------------------------------------------------------

# The policy these cases assert, in minutes. Spelled out rather than read back
# from the Lambda, so a case says what the fleet is supposed to do instead of
# following whatever the constants happen to hold;
# case_absolute_runner_lifetime_is_13h30m is what ties the two together.
SOFT_CAP_MINUTES = 12 * 60          # MAX_INSTANCE_AGE_HOURS: stop taking new work
DRAIN_GRACE_MINUTES = 90            # time an in-flight job gets to finish
HARD_CEILING_MINUTES = SOFT_CAP_MINUTES + DRAIN_GRACE_MINUTES   # 13h30m, unconditional


def runner_record(instance_id="i-aged", busy=True, status="online", runner_id=77):
    """One entry as GitHub's /actions/runners list returns it."""
    return {"id": runner_id, "name": f"runner-{instance_id}", "busy": busy, "status": status}


def age_poll(age_minutes, runners=(), runners_error=False, delete_error=False,
             instance_id="i-aged", runs=(), terminate_error=None, recheck=None,
             extra_instances=(), create_tags_error=None):
    """One cleanup poll over a single running runner of the given age.

    Returns (result, ec2, github, stdout). Driving the real handler rather than
    age_policy() alone is deliberate: it is the wiring, not the predicate, that
    decides whether an instance is actually terminated.
    """
    ec2 = FakeEC2([instance(instance_id, "c7g.metal", "running", age_minutes, arch="arm64",
                            tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})]
                  + list(extra_instances),
                  terminate_error=terminate_error, create_tags_error=create_tags_error)
    github = FakeGitHub(runs=list(runs), runners=list(runners), recheck=recheck,
                        runners_error=runners_error, delete_error=delete_error)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = cleanup(ec2, github)["handler"]({}, None)
    return result, ec2, github, buf.getvalue()


def terminated_ids(ec2):
    return [i for kw in ec2.ops("terminate_instances") for i in kw["InstanceIds"]]


def still_running(ec2):
    """Instances the poll left running, read off the fake's state.

    Call counts answer "was terminate_instances invoked". This answers "is the
    instance still there", which is the question a case about not killing a
    runner is actually asking.
    """
    return sorted(i["InstanceId"] for i in ec2.instances
                  if i["State"]["Name"] == "running")


def case_busy_runner_past_the_soft_cap_is_drained_not_killed():
    """ejc3/fcvm#884: a job in flight at 12h must be allowed to finish.

    The pre-fix Lambda terminated at MAX_INSTANCE_AGE_HOURS regardless of busy.
    On 2026-08-28/29 that killed i-09fff3a7d97fd4066 at 12.07h and
    i-02fefa9deeb59e9c8 at 12.02h, both mid-job, both reported to GitHub as
    "The self-hosted runner lost communication with the server".
    """
    result, ec2, github, _ = age_poll(SOFT_CAP_MINUTES + 30, runners=[runner_record()])
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["draining"] == ["i-aged"], result
    # And it is NOT deregistered while busy. GitHub documents that DELETE as
    # "forces the removal of a self-hosted runner" and says nothing about a job
    # the runner is part-way through; a forced removal that ends the job is the
    # failure this case exists to prevent. The runner stops taking new work by
    # being terminated on the first poll that sees it idle, which is at most one
    # 5-minute interval after its job ends.
    assert github.deletes == [], github.deletes


def case_busy_runner_just_under_the_hard_ceiling_is_still_draining():
    """The grace is a real window, not a rounding error on the soft cap."""
    result, ec2, _, _ = age_poll(HARD_CEILING_MINUTES - 5, runners=[runner_record()])
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["draining"] == ["i-aged"], result


def case_busy_runner_past_the_hard_ceiling_is_terminated():
    """The ceiling is unconditional. ejc3/fcvm#871's wedged host reports busy forever.

    Draining on `busy` is only safe because this bound exists: a host whose
    scheduler has failed holds its job for as long as it is alive, so waiting for
    "not busy" is waiting for something that never comes.
    """
    result, ec2, github, _ = age_poll(HARD_CEILING_MINUTES + 5, runners=[runner_record()])
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result
    assert github.deletes, "the runner must be deregistered as well as terminated"


def case_hard_ceiling_kill_of_a_busy_runner_is_loud():
    """The log line is the only trace that the loss was ours and not AWS's.

    All three causes render identically on GitHub as "lost communication with
    the server", so the Lambda has to say which one it was.
    """
    _, _, _, out = age_poll(HARD_CEILING_MINUTES + 5, runners=[runner_record()])
    assert "HARD-CEILING KILL" in out, out
    assert "not an AWS spot reclaim" in out, out
    assert "busy=True" in out, out
    assert termination_events(out) == [{
        "event": "runner_termination_accepted", "instance_id": "i-aged", "region": REGION, "reason": "hard-ceiling",
    }]


def case_idempotent_termination_and_non_metal_hosts_supply_no_cause():
    # EC2 accepts an idempotent TerminateInstances even after a Spot interruption started.
    for state, name, role in (
        ("shutting-down", "github-runner-x86_64", "github-runner"),
        ("terminated", "github-runner-x86_64", "github-runner"),
        ("running", "ami-builder-temp", "github-runner"),
        ("running", "github-app-runner", "github-runner"),
        ("running", "github-runner-x86_64", "ami-builder"),
    ):
        host = instance("i-test", "r5d.metal", state, 14 * 60, tags={"Name": name, "Role": role})
        ec2 = FakeEC2([host])
        module = cleanup(ec2, FakeGitHub())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            accepted = module["terminate"](host, "hard-ceiling")
        assert accepted is True, (state, name)
        assert not termination_events(buf.getvalue()), (state, name, role, buf.getvalue())


def case_unusable_metadata_or_ec2_receipt_preserves_the_accepted_hard_ceiling():
    class PartialReceipt(FakeEC2):
        def terminate_instances(self, **kw):
            super().terminate_instances(**kw)
            return {"TerminatingInstances": [None, {"InstanceId": "i-test", "PreviousState": None}]}

    for tags in (None, [None, {}, {"Key": ["invalid"]}],
                 [{"Key": "Role", "Value": "github-runner"}, {"Key": "Name", "Value": "github-runner-x86_64"}]):
        host = instance("i-test", "r5d.metal", "running", 14 * 60)
        host["Tags"] = tags
        ec2 = PartialReceipt([host])
        module = cleanup(ec2, FakeGitHub())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert module["terminate"](host, "hard-ceiling") is True
        assert host["State"]["Name"] == "shutting-down"
        assert not termination_events(buf.getvalue())


def case_idle_runner_past_the_soft_cap_is_terminated_immediately():
    """Draining is not a reprieve: an idle over-age runner goes now.

    This is what keeps the drain from becoming a way to live longer. It is also
    the only mechanism stopping a drained runner picking up new work, so it must
    fire on the first poll that observes idleness, not at lease expiry.
    """
    result, ec2, github, _ = age_poll(SOFT_CAP_MINUTES + 5,
                                      runners=[runner_record(busy=False)])
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["over_age"] == ["i-aged"], result
    assert result["draining"] == [], result
    assert result["hard_killed"] == [], result
    assert github.deletes, "an idle drained runner must be deregistered"


def case_unreachable_github_drains_inside_the_grace():
    """No answer from GitHub is not evidence that the runner is idle.

    Reading an API failure as "idle" would terminate a runner mid-job on every
    GitHub blip, which is ejc3/fcvm#884 again with a different trigger. The ceiling below
    is what makes it safe to wait instead.
    """
    result, ec2, _, _ = age_poll(SOFT_CAP_MINUTES + 30, runners_error=True)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["draining"] == ["i-aged"], result


def case_unreachable_github_is_still_terminated_at_the_ceiling():
    """The ceiling cannot be deferred by a GitHub error.

    get_runners() swallows the exception and returns {}, so the reaper has no
    record at all for this instance - exactly the state in which a bound that
    needed one would leak the instance forever.
    """
    result, ec2, _, out = age_poll(HARD_CEILING_MINUTES + 5, runners_error=True)
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["over_age"] == ["i-aged"], result
    assert result["hard_killed"] == ["i-aged"], result
    assert "HARD-CEILING KILL" in out, out


def case_runner_missing_from_github_is_still_terminated_at_the_ceiling():
    """GitHub answers and has no record for this instance: same outcome."""
    result, ec2, _, _ = age_poll(HARD_CEILING_MINUTES + 5, runners=[])
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result


def case_ceiling_terminates_even_when_deregistration_fails():
    """A failed DELETE must not abort the terminate that follows it."""
    result, ec2, github, _ = age_poll(HARD_CEILING_MINUTES + 5, runners=[runner_record()],
                                      delete_error=True)
    assert github.deletes, "the deregistration must at least be attempted"
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result


def case_busy_runner_under_the_soft_cap_is_untouched():
    """Ordinary life is unchanged: renew the lease, terminate nothing."""
    result, ec2, github, _ = age_poll(SOFT_CAP_MINUTES - 60, runners=[runner_record()])
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["draining"] == [], result
    assert result["over_age"] == [], result
    assert result["renewed"] == ["i-aged"], result
    assert github.deletes == [], github.deletes


def case_age_policy_ceiling_ignores_every_reported_runner_state():
    """Past the ceiling the verdict is the same for every possible input.

    The point of the ceiling is that it is computable from the launch time
    alone. Anything it consulted - a busy flag, a status, a tag, a GitHub
    response - is something that can be missing or wrong, and a bound that can be
    deferred by a broken component is not a bound.
    """
    module = cleanup(FakeEC2(), FakeGitHub())
    policy = module["age_policy"]
    launched = NOW - timedelta(minutes=HARD_CEILING_MINUTES + 1)
    states = [
        None, {},
        {"busy": True, "status": "online"},
        {"busy": True, "status": "offline"},
        {"busy": True, "status": None},
        {"busy": False, "status": "online"},
        {"busy": None, "status": None},
        {"status": "online"},
        {"id": 1},
    ]
    for state in states:
        verdict = policy(NOW, launched, state)
        assert verdict == module["TERMINATE_CEILING"], (state, verdict)


def case_malformed_github_timestamp_cannot_block_the_ceiling():
    """A bad value from GitHub must not abort the poll before anything is reaped.

    get_stuck_runners() runs before the age phase. parse_ts() used to hand back a
    NAIVE datetime for a timestamp carrying no timezone designator, and comparing
    that to the aware `now` raises TypeError out of the entire poll: no lease
    renewals, no reaping, and in particular no hard ceiling. That is the ceiling
    being deferred by a GitHub value, which is the one thing it must never be.
    """
    result, ec2, _, _ = age_poll(
        HARD_CEILING_MINUTES + 5, runners=[runner_record()],
        runs=[{"id": 1, "status": "in_progress", "run_started_at": "2026-08-07T16:00:00"}])
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result


def case_a_bad_runner_record_cannot_block_the_ceiling():
    """One unusable entry in GitHub's runner list must not kill the poll.

    The orphan phase calls runner_name.startswith() on every key, so a record whose
    name is not a string raises AttributeError out of the whole invocation, and
    every instance - including one past the ceiling - survives it.
    """
    result, ec2, _, _ = age_poll(
        HARD_CEILING_MINUTES + 5,
        runners=[{"id": 1, "name": None, "busy": True, "status": "online"},
                 runner_record()])
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result


def case_one_unreadable_instance_cannot_block_another_ceiling_kill():
    """A malformed EC2 record must cost that instance, not the whole sweep.

    The age of an instance with no LaunchTime cannot be computed, so there is no
    safe verdict for it and it is skipped and logged. What must not happen is the
    exception ending the loop, because everything after it - here a runner well
    past the hard ceiling - then outlives the bound.
    """
    broken = instance("i-broken", "c7g.metal", "running", 120, arch="arm64")
    del broken["LaunchTime"]
    aged = instance("i-aged", "c7g.metal", "running", HARD_CEILING_MINUTES + 5, arch="arm64",
                    tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})
    ec2 = FakeEC2([broken, aged])
    github = FakeGitHub(runners=[runner_record()])
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        result = cleanup(ec2, github)["handler"]({}, None)
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result
    assert "i-broken" in buf.getvalue(), "the skipped instance must be named in the log"


def cleanup_emf(buf):
    for line in buf.getvalue().splitlines():
        if line.startswith("{") and "OldestRunnerAgeMinutes" in line:
            return json.loads(line)
    return None


def case_cleanup_publishes_the_fleet_size_and_oldest_runner_age():
    """too-many-runners and runner-long-running alarm on these, so every sweep must emit them.

    The alarms used to query the Role tag through Metrics Insights, which is not an EC2
    dimension, so they never had data. A sweep that stops emitting must be caught by
    runner-cleanup-silent, which only works if a healthy sweep always emits.
    """
    ec2 = FakeEC2([instance("i-new", "c7g.metal", "running", 10, arch="arm64"),
                   instance("i-old", "c7g.metal", "running", 95, arch="arm64")])
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        cleanup(ec2, FakeGitHub(runners=[runner_record()]))["handler"]({}, None)
    emf = cleanup_emf(buf)
    assert emf is not None, buf.getvalue()
    spec = emf["_aws"]["CloudWatchMetrics"][0]
    assert spec["Namespace"] == "GitHubRunners" and spec["Dimensions"] == [[]], spec
    assert emf["LiveRunners"] == 2, emf
    assert 94 <= emf["OldestRunnerAgeMinutes"] <= 96, emf


def case_cleanup_metrics_survive_an_instance_with_no_launch_time():
    broken = instance("i-broken", "c7g.metal", "running", 120, arch="arm64")
    del broken["LaunchTime"]
    ec2 = FakeEC2([broken, instance("i-ok", "c7g.metal", "running", 30, arch="arm64")])
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        cleanup(ec2, FakeGitHub(runners=[runner_record()]))["handler"]({}, None)
    emf = cleanup_emf(buf)
    assert emf is not None and emf["LiveRunners"] == 2, buf.getvalue()
    assert 29 <= emf["OldestRunnerAgeMinutes"] <= 31, emf


def case_stuck_scan_still_works_on_a_timestamp_with_no_offset():
    """Surviving a bad timestamp is not enough; the scan must still do its job.

    The handler now swallows anything get_stuck_runners() throws, so a naive
    timestamp would no longer kill the poll - it would silently disable the
    MAX_JOB_RUNTIME_MINUTES reaper for that invocation instead, which is the
    fail-open form of the same bug. parse_ts() stamping UTC is what keeps the scan
    working rather than merely surviving.
    """
    stale = (NOW - timedelta(minutes=300)).replace(tzinfo=None).isoformat()
    ec2 = FakeEC2([instance("i-stuck", "c7g.metal", "running", 60, arch="arm64",
                            tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})])
    github = FakeGitHub(
        runners=[runner_record("i-stuck")],
        runs=[{"id": 5, "status": "in_progress", "run_started_at": stale}],
        jobs={5: [{"name": "Host-Root-arm64", "status": "in_progress",
                   "started_at": stale, "runner_name": "runner-i-stuck",
                   "labels": ["self-hosted", "Linux", "ARM64"]}]},
    )
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, github)["handler"]({}, None)
    assert result["stuck_terminated"] == ["i-stuck"], result
    assert terminated_ids(ec2) == ["i-stuck"], terminated_ids(ec2)


def case_a_failing_stuck_scan_cannot_block_the_ceiling():
    """Whatever get_stuck_runners() does with a payload, the reaping still runs.

    It is the only GitHub-derived phase ahead of the age phase and it parses
    arbitrary API responses, so it is the likeliest thing to throw something
    nobody predicted. Injecting the failure directly covers the shapes a fixture
    cannot enumerate.
    """
    ec2 = FakeEC2([instance("i-aged", "c7g.metal", "running", HARD_CEILING_MINUTES + 5,
                            arch="arm64",
                            tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})])
    module = cleanup(ec2, FakeGitHub(runners=[runner_record()]))

    def explode(pat, now):
        raise RuntimeError("GitHub returned something unparseable")

    module["get_stuck_runners"] = explode
    with contextlib.redirect_stdout(io.StringIO()):
        result = module["handler"]({}, None)
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result


def case_drain_outranks_an_expired_lease():
    """A draining runner is not handed back to the lease phase.

    A runner that drains does not renew, so its lease expires 60 minutes later
    while it is still inside the grace. If the drain fell through instead of
    ending the iteration, the lease phase would terminate it on that evidence -
    which is the original defect wearing a different hat, since "GitHub did not
    answer" is why the runner is draining in the first place.
    """
    ec2 = FakeEC2([instance("i-aged", "c7g.metal", "running", SOFT_CAP_MINUTES + 30,
                            arch="arm64",
                            tags={"LeaseExpires": (NOW - timedelta(minutes=45)).isoformat()})])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub(runners_error=True))["handler"]({}, None)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["draining"] == ["i-aged"], result
    assert result["expired"] == [], result


def case_the_ceiling_fires_at_the_ceiling_not_after_it():
    """Exactly 13h30m is over, not under. Pins >= against a silent >.

    A boundary only reached by a test at the boundary; +/-5 minutes on either
    side cannot tell the two comparisons apart.
    """
    module = cleanup(FakeEC2(), FakeGitHub())
    policy, busy = module["age_policy"], {"id": 1, "busy": True, "status": "online"}
    exactly = NOW - timedelta(minutes=HARD_CEILING_MINUTES)
    a_moment_earlier = NOW - timedelta(minutes=HARD_CEILING_MINUTES, microseconds=-1)
    assert policy(NOW, exactly, busy) == module["TERMINATE_CEILING"]
    assert policy(NOW, a_moment_earlier, busy) == module["DRAIN"]
    # And the soft cap keeps its own boundary: exactly 12h is still ordinary life.
    assert policy(NOW, NOW - timedelta(minutes=SOFT_CAP_MINUTES), busy) == module["KEEP"]


def case_a_failed_terminate_is_never_reported_as_a_termination():
    """A terminate that EC2 rejects leaves the instance RUNNING. Say so.

    The per-instance guard around the loop body must not absorb this. An
    invocation that swallows the rejection, returns terminated=[] and logs it as
    an unreadable EC2 *record* is claiming the fleet's only lifetime bound took
    effect when the instance is still up: fail-open, and mislabelled at that.
    """
    result, ec2, _, out = age_poll(
        HARD_CEILING_MINUTES + 5, runners=[runner_record()],
        terminate_error=FakeClientError("UnauthorizedOperation"))
    assert terminated_ids(ec2) == ["i-aged"], "the terminate must at least be attempted"
    assert result["terminated"] == [], result
    assert result["hard_killed"] == [], result
    assert result["terminate_failed"] == ["i-aged"], result
    assert "TERMINATE FAILED" in out, out
    assert "UNREADABLE INSTANCE RECORD" not in out, out


def case_a_record_with_no_instance_id_cannot_stop_the_later_phases():
    """The sweep's guard names "no InstanceId", so that input must be survivable.

    The stuck-job phase rebuilds the instance-id set from the same reservations
    OUTSIDE the per-instance guard. One record without the key raised KeyError there
    and took every later phase with it - the stuck-job reaper, the orphan cleanup,
    the AMI and stalled-launch sweeps and the launcher - on every poll for as long
    as the record existed.
    """
    nameless = instance("i-nameless", "c7g.metal", "running", 120, arch="arm64")
    del nameless["InstanceId"]
    stalled = instance("i-stalled", "c5d.metal", "pending", 30)
    result, ec2, _, _ = age_poll(HARD_CEILING_MINUTES + 5, runners=[runner_record()],
                                 extra_instances=[nameless, stalled])
    assert result["hard_killed"] == ["i-aged"], result
    # The stalled-launch phase runs after the sweep; if the KeyError is back, the
    # poll never gets there.
    assert result["stalled_launches"] == ["i-stalled"], result


def case_an_idle_verdict_is_rechecked_before_the_runner_is_terminated():
    """The busy flag read at the top of the poll is seconds stale by now.

    Between that read and this terminate comes the rest of the poll. GitHub hands
    out jobs the whole time, so terminating a runner past the soft cap on the
    ORIGINAL observation destroys the job it picked up in the gap - and on that path
    the poll reports the benign "GitHub reports it idle", so the HARD-CEILING KILL
    line would not even record the loss.
    """
    result, ec2, _, _ = age_poll(
        SOFT_CAP_MINUTES + 5,
        runners=[runner_record(busy=False)],
        recheck={77: {"id": 77, "name": "runner-i-aged", "busy": True, "status": "online"}})
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["draining"] == ["i-aged"], result


def case_an_unanswerable_recheck_drains_rather_than_terminating():
    """If the re-read fails there is no fresh evidence, so do not act on stale.

    Costs at most the rest of the grace window, which the ceiling bounds.
    """
    result, ec2, _, _ = age_poll(SOFT_CAP_MINUTES + 5,
                                 runners=[runner_record(busy=False)], recheck={77: None})
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["draining"] == ["i-aged"], result


def case_a_confirmed_idle_runner_is_still_terminated_at_the_soft_cap():
    """The re-check must not turn the drain into a way to live forever."""
    result, ec2, github, _ = age_poll(SOFT_CAP_MINUTES + 5,
                                      runners=[runner_record(busy=False)])
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["over_age"] == ["i-aged"], result
    assert github.deletes, "an idle drained runner must be deregistered"


def case_a_ceiling_kill_of_an_idle_runner_is_quiet():
    """Loud means "we may have destroyed work", so it must not cry wolf.

    A runner can reach the ceiling and only then be observed idle: GitHub was
    unreachable for the whole grace window and answers on the last poll. That is a
    clean reap, and printing HARD-CEILING KILL for it would report a job loss that
    did not happen - the inverse of the mislabelling in ejc3/fcvm#884.
    """
    result, ec2, _, out = age_poll(HARD_CEILING_MINUTES + 5,
                                   runners=[runner_record(busy=False)])
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["over_age"] == ["i-aged"], result
    assert result["hard_killed"] == [], result
    assert "HARD-CEILING KILL" not in out, out


def case_a_busy_runner_is_not_deregistered_when_ec2_cannot_be_read():
    """The orphan phase must not read "could not ask EC2" as "the instance is gone".

    It deregisters a runner whose instance has disappeared, and GitHub documents
    that DELETE as forcing the removal. One transient DescribeInstances failure
    therefore forced out a runner in the middle of a job, which is exactly the
    class of loss this file is trying to stop.
    """
    # Deliberately NOT in the sweep's running set, so the cross-check there cannot
    # answer for this and get_instance_state's own verdict is what is under test.
    ec2 = FakeEC2([], lookup_error=FakeClientError("RequestLimitExceeded"))
    github = FakeGitHub(runners=[runner_record("i-live")])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, github)["handler"]({}, None)
    assert github.deletes == [], github.deletes
    assert result["orphans_cleaned"] == [], result
    assert terminated_ids(ec2) == [], terminated_ids(ec2)


def case_a_runner_whose_instance_really_is_gone_is_still_deregistered():
    """The other half: EC2 saying "no such instance" must still clean the orphan.

    A terminated instance drops out of DescribeInstances entirely about an hour
    later and the call then raises InvalidInstanceID.NotFound, so "gone" arrives
    as an exception too. Telling the two apart is the whole point.
    """
    ec2 = FakeEC2([], lookup_error=FakeClientError("InvalidInstanceID.NotFound"))
    github = FakeGitHub(runners=[runner_record("i-vanished")])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, github)["handler"]({}, None)
    assert result["orphans_cleaned"] == ["runner-i-vanished"], result
    assert github.deletes, "the orphaned registration must be removed"


def case_the_age_sweep_runs_before_the_optional_cleanups():
    """Phase order is a safety property, because a Lambda timeout is not catchable.

    Everything ahead of the sweep can spend the 240-second budget. The orphan scan
    issues one EC2 describe per registered runner and deregisters at a 10-second
    timeout, and the stuck-job scan can spend eleven GitHub calls at five seconds
    each. If either runs long the invocation dies before a single instance has been
    examined, and the hard ceiling simply does not happen that poll - with nothing
    able to catch it and nothing in this account alarming on Lambda errors. So the
    bound goes first and the optional work goes after it.
    """
    journal = []
    ec2 = FakeEC2([instance("i-aged", "c7g.metal", "running", HARD_CEILING_MINUTES + 5,
                            arch="arm64",
                            tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})],
                  journal=journal)
    github = FakeGitHub(
        runners=[runner_record(), {"id": 99, "name": "runner-i-vanished",
                                   "busy": False, "status": "offline"}],
        runs=[run(1, "in_progress")], journal=journal)
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, github)["handler"]({}, None)
    assert result["hard_killed"] == ["i-aged"], result
    assert result["orphans_cleaned"] == ["runner-i-vanished"], result

    kill = journal.index("ec2:terminate:i-aged")
    orphan_delete = next(i for i, e in enumerate(journal) if e.startswith("github:DELETE:/actions/runners/99"))
    stuck_scan = next(i for i, e in enumerate(journal) if "/actions/runs?status=in_progress" in e)
    assert kill < orphan_delete, journal
    assert kill < stuck_scan, journal


def case_a_runner_record_with_no_id_is_not_acted_on():
    """A record with no id can be neither re-read nor deregistered, so drop it.

    Keeping it lets two things happen. The idle path terminates on a snapshot it
    cannot confirm, because the fresh re-check is skipped when there is no id to
    re-read. And the orphan phase indexes runner_info['id'] directly, so a None
    would be formatted straight into the DELETE URL. Dropping it in get_runners
    makes the instance simply unknown, which drains and dies at the ceiling.
    """
    result, ec2, github, _ = age_poll(
        SOFT_CAP_MINUTES + 5,
        runners=[{"name": "runner-i-aged", "busy": False, "status": "online"}])
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["draining"] == ["i-aged"], result
    assert not any("None" in url for url in github.requests), github.requests


def case_a_rejected_stuck_reap_does_not_kill_the_poll():
    """The stuck-job reap must go through terminate() like every other site.

    It called ec2.terminate_instances directly, outside any guard, so one rejected
    call raised out of the handler and took every later phase with it - including
    the queued-job launcher, which this file calls the last line of defence for
    webhooks GitHub does not redeliver. The reorder widened that: the orphan
    cleanup used to have run by this point and now has not.
    """
    stale = (NOW - timedelta(minutes=300)).isoformat()
    ec2 = FakeEC2([instance("i-stuck", "c7g.metal", "running", 60, arch="arm64",
                            tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})],
                  terminate_error=FakeClientError("UnauthorizedOperation"))
    github = FakeGitHub(
        runners=[runner_record("i-stuck")],
        runs=[{"id": 5, "status": "in_progress", "run_started_at": stale}],
        jobs={5: [{"name": "Host-Root-arm64", "status": "in_progress", "started_at": stale,
                   "runner_name": "runner-i-stuck",
                   "labels": ["self-hosted", "Linux", "ARM64"]},
                  job("queued", "arm64")]})
    invoker = FakeLambdaClient()
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        result = cleanup(ec2, github, invoker)["handler"]({}, None)
    assert result["stuck_terminated"] == [], result
    assert result["terminate_failed"] == ["i-stuck"], result
    assert "TERMINATE FAILED" in buf.getvalue()
    # The launcher is the LAST phase, so reaching it proves the poll survived.
    # It is also the phase that matters most: GitHub does not redeliver webhooks,
    # so this poll is the only retry a queued job gets.
    assert invoker.arch_invokes() == {"arm64": 1}, invoker.arch_invokes()


def runner_image(image_id, purpose, age_hours, snapshot=None):
    """One DescribeImages record of a runner image, as ejc3/fcvm's build tags it."""
    created = (NOW - timedelta(hours=age_hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    mappings = [{"DeviceName": "/dev/sda1", "Ebs": {"SnapshotId": snapshot}}] if snapshot else []
    return {"ImageId": image_id, "CreationDate": created, "BlockDeviceMappings": mappings,
            "Tags": [{"Key": "Purpose", "Value": purpose}]}


def case_unpublished_runner_images_are_pruned_after_a_day_and_published_ones_never():
    """A candidate no run judged and an image a run rejected go a day after creation, with their
    snapshots. A younger one may still be under its boot test. An image tagged github-runner is
    left alone even when the listing returns it: the tag is read from the record, not trusted
    to the filter."""
    ec2 = FakeEC2(images=[
        runner_image("ami-old-candidate", "github-runner-candidate", 25, "snap-old-candidate"),
        runner_image("ami-old-failed", "github-runner-failed", 300, "snap-old-failed"),
        runner_image("ami-new-candidate", "github-runner-candidate", 23, "snap-new-candidate"),
        runner_image("ami-published", "github-runner", 300, "snap-published"),
        runner_image("ami-failed-without-snapshot", "github-runner-failed", 30),
    ])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub())["prune_unpublished_runner_images"](NOW)
    listing = next(kw for name, kw in ec2.calls if name == "describe_images")
    assert listing["Owners"] == ["self"], listing
    assert listing["Filters"] == [{"Name": "tag:Purpose",
                                   "Values": ["github-runner-candidate", "github-runner-failed"]}], listing
    assert [kw["ImageId"] for name, kw in ec2.calls if name == "deregister_image"] == [
        "ami-old-candidate", "ami-old-failed", "ami-failed-without-snapshot"], ec2.calls
    assert [kw["SnapshotId"] for name, kw in ec2.calls if name == "delete_snapshot"] == [
        "snap-old-candidate", "snap-old-failed"], ec2.calls
    # an image is deregistered before its snapshot is deleted: EC2 refuses the other order
    order = [name for name, _ in ec2.calls if name in ("deregister_image", "delete_snapshot")]
    assert order == ["deregister_image", "delete_snapshot", "deregister_image", "delete_snapshot",
                     "deregister_image"], order
    assert result == {"deregistered": ["ami-old-candidate", "ami-old-failed", "ami-failed-without-snapshot"],
                      "snapshots_deleted": ["snap-old-candidate", "snap-old-failed"],
                      "orphan_snapshots_deleted": [], "errors": 0}, result


def runner_snapshot(snapshot_id, age_hours, purpose="github-runner"):
    """One DescribeSnapshots record of a runner image's snapshot."""
    return {"SnapshotId": snapshot_id, "StartTime": NOW - timedelta(hours=age_hours),
            "Tags": [{"Key": "Purpose", "Value": purpose}]}


def case_a_snapshot_whose_delete_was_refused_is_collected_on_a_later_poll():
    """DeleteSnapshot refused after DeregisterImage leaves a snapshot no image leads to. The
    next poll finds it by its tag and deletes it; the poll that failed does not ask twice."""
    ec2 = FakeEC2(images=[runner_image("ami-old", "github-runner-failed", 48, "snap-old")],
                  snapshots=[runner_snapshot("snap-old", 48)],
                  delete_snapshot_error=FakeClientError("RequestLimitExceeded"))
    with contextlib.redirect_stdout(io.StringIO()):
        first = cleanup(ec2, FakeGitHub())["prune_unpublished_runner_images"](NOW)
    assert first["deregistered"] == ["ami-old"] and first["errors"] == 1, first
    assert [kw["SnapshotId"] for name, kw in ec2.calls if name == "delete_snapshot"] == ["snap-old"], ec2.calls

    ec2.delete_snapshot_error = None
    ec2.calls.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        second = cleanup(ec2, FakeGitHub())["prune_unpublished_runner_images"](NOW)
    assert second == {"deregistered": [], "snapshots_deleted": [],
                      "orphan_snapshots_deleted": ["snap-old"], "errors": 0}, second
    listing = next(kw for name, kw in ec2.calls if name == "describe_snapshots")
    assert listing == {"OwnerIds": ["self"],
                       "Filters": [{"Name": "tag:Purpose", "Values": ["github-runner"]}]}, listing


def case_only_old_unreferenced_runner_snapshots_are_orphans_and_a_poll_deletes_a_bounded_number():
    """A snapshot some image names is in use, published or not. A young one may belong to an
    image still being created. One with another tag is not a runner image's, whatever the
    listing returned."""
    ec2 = FakeEC2(
        images=[runner_image("ami-published", "github-runner", 300, "snap-published"),
                runner_image("ami-new-candidate", "github-runner-candidate", 1, "snap-candidate")],
        snapshots=[runner_snapshot("snap-published", 300), runner_snapshot("snap-candidate", 1),
                   runner_snapshot("snap-a-young-orphan", 23), runner_snapshot("snap-a-other", 300, "backup")]
        + [runner_snapshot(f"snap-orphan-{n}", 30 + n) for n in range(5)])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub())["prune_unpublished_runner_images"](NOW)
    assert result == {"deregistered": [], "snapshots_deleted": [],
                      "orphan_snapshots_deleted": ["snap-orphan-0", "snap-orphan-1", "snap-orphan-2"],
                      "errors": 0}, result
    assert [kw["SnapshotId"] for name, kw in ec2.calls if name == "delete_snapshot"] == [
        "snap-orphan-0", "snap-orphan-1", "snap-orphan-2"], ec2.calls
    # What "in use" means is every image of this account, disabled ones included: no tag filter.
    listings = [kw for name, kw in ec2.calls if name == "describe_images" and not kw.get("Filters")]
    assert listings == [{"Owners": ["self"], "IncludeDisabled": True}], ec2.calls


def case_one_orphan_refused_on_every_poll_does_not_hold_back_the_others():
    """The orphans go in a fixed order: a snapshot EC2 always refuses must cost one try, not the pass."""
    ec2 = FakeEC2(snapshots=[runner_snapshot(f"snap-orphan-{n}", 30 + n) for n in range(4)])
    ec2.refused_snapshots = {"snap-orphan-0"}
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = cleanup(ec2, FakeGitHub())["prune_unpublished_runner_images"](NOW)
    assert result["orphan_snapshots_deleted"] == ["snap-orphan-1", "snap-orphan-2"], result
    assert result["errors"] == 1, result
    assert "InvalidSnapshot.InUse" in buf.getvalue(), buf.getvalue()


def case_one_poll_prunes_a_bounded_number_of_images():
    ec2 = FakeEC2(images=[runner_image(f"ami-{n}", "github-runner-failed", 48, f"snap-{n}") for n in range(7)])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub())["prune_unpublished_runner_images"](NOW)
    assert result["deregistered"] == ["ami-0", "ami-1", "ami-2"], result


def case_a_rejected_image_prune_does_not_kill_the_poll():
    """The prune is optional work in the middle of the poll: a refused DeregisterImage or
    DeleteSnapshot is counted and the launcher still runs."""
    for errors in ({"deregister_error": FakeClientError("UnauthorizedOperation")},
                   {"delete_snapshot_error": FakeClientError("InvalidSnapshot.InUse")}):
        ec2 = FakeEC2(images=[runner_image("ami-old", "github-runner-failed", 48, "snap-old")], **errors)
        queued = run(9, "queued")
        github = FakeGitHub(runs=[queued], jobs={queued["id"]: [job("queued", "x86_64")]})
        invoker = FakeLambdaClient()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = cleanup(ec2, github, invoker)["handler"]({}, None)
        pruned = [] if "deregister_error" in errors else ["ami-old"]
        assert result["unpublished_images_pruned"] == pruned, result
        event = next(json.loads(line) for line in buf.getvalue().splitlines()
                     if line.startswith("{") and '"runner_image_prune"' in line)
        assert event["errors"] == 1, event
        assert invoker.arch_invokes() == {"x86_64": 1}, invoker.arch_invokes()


def case_a_failing_prune_runs_last_and_never_costs_the_launcher():
    """The prune is the poll's last work: a listing that raises is counted, and the launcher has already run.
    With under a minute of the invocation left it is skipped."""
    ec2 = FakeEC2(images=[runner_image("ami-old", "github-runner-failed", 48, "snap-old")])
    ec2.prune_listing_error = FakeClientError("RequestLimitExceeded")
    queued = run(9, "queued")
    github = FakeGitHub(runs=[queued], jobs={queued["id"]: [job("queued", "x86_64")]})
    invoker = FakeLambdaClient()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = cleanup(ec2, github, invoker)["handler"]({}, None)
    assert result["unpublished_images_pruned"] == [], result
    assert invoker.arch_invokes() == {"x86_64": 1}, invoker.arch_invokes()
    # Last: the prune's own listing is the poll's final EC2 call.
    name, kw = ec2.calls[-1]
    assert name == "describe_images" and "github-runner-candidate" in str(kw.get("Filters")), ec2.calls[-3:]
    event = next(json.loads(line) for line in buf.getvalue().splitlines()
                 if line.startswith("{") and '"runner_image_prune"' in line)
    assert event["errors"] == 1, event

    class Short:
        def get_remaining_time_in_millis(self):
            return 45000
    ec2 = FakeEC2(images=[runner_image("ami-old", "github-runner-failed", 48, "snap-old")])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = cleanup(ec2, FakeGitHub(), FakeLambdaClient())["handler"]({}, Short())
    assert result["unpublished_images_pruned"] == [], result
    assert "Image prune skipped with under 60s" in buf.getvalue()
    assert not [kw for name, kw in ec2.calls if name == "describe_images" and kw.get("Filters")
                and "github-runner-candidate" in str(kw)], ec2.calls


def case_a_rejected_ami_builder_terminate_does_not_kill_the_poll():
    """Same class, the other raw call site."""
    ec2 = FakeEC2([instance("i-ami", "c7g.metal", "running", 200,
                            tags={"Name": "ami-builder-temp"})],
                  terminate_error=FakeClientError("UnauthorizedOperation"))
    queued = run(9, "queued")
    github = FakeGitHub(runs=[queued], jobs={queued["id"]: [job("queued", "x86_64")]})
    invoker = FakeLambdaClient()
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, github, invoker)["handler"]({}, None)
    assert result["ami_builder_terminated"] == [], result
    assert invoker.arch_invokes() == {"x86_64": 1}, invoker.arch_invokes()


def case_a_runner_is_deregistered_only_after_ec2_accepts_the_terminate():
    """Deregistering first, then failing to terminate, is the worst outcome.

    It forces a runner out of GitHub - which is how a job in flight dies - and
    leaves the instance alive anyway. The next poll then has no GitHub record for
    it, so it reads as unknown, drains, and is finally hard-killed 85 minutes
    later while being loudly reported as work we may have destroyed. Terminate
    first: if EC2 refuses, the runner keeps working and keeps its registration.
    """
    result, ec2, github, _ = age_poll(
        SOFT_CAP_MINUTES + 5, runners=[runner_record(busy=False)],
        terminate_error=FakeClientError("UnauthorizedOperation"))
    assert result["terminate_failed"] == ["i-aged"], result
    assert github.deletes == [], github.deletes


def case_a_failed_ceiling_terminate_is_not_announced_as_a_dead_job():
    """HARD-CEILING KILL says a job "is now dead". Only say it if it is.

    Logging before attempting the call produced both "is now dead" and "STILL
    RUNNING" for one instance in one poll, and counted it in hard_killed - the
    number documented as work we may have destroyed.
    """
    result, _, github, out = age_poll(
        HARD_CEILING_MINUTES + 5, runners=[runner_record()],
        terminate_error=FakeClientError("UnauthorizedOperation"))
    assert result["hard_killed"] == [], result
    assert "HARD-CEILING KILL" not in out, out
    assert not termination_events(out), out
    assert "TERMINATE FAILED" in out, out
    # And the runner keeps its registration. Deregistering first, then failing to
    # terminate, forces a live runner out of GitHub (killing whatever it runs) and
    # leaves the instance up regardless - the worst of both, for no gain.
    assert github.deletes == [], github.deletes


def case_a_running_instance_is_never_deregistered_on_a_notfound_blip():
    """DescribeInstances is eventually consistent; the bulk read is the witness.

    AWS documents InvalidInstanceID.NotFound as transient after RunInstances, so
    it is not by itself proof that an instance is gone. The sweep has already
    listed every running runner instance this poll, so if the id is in that list
    it is demonstrably alive and its registration must be left alone.
    """
    ec2 = FakeEC2([instance("i-live", "c7g.metal", "running", 60, arch="arm64",
                            tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})],
                  lookup_error=FakeClientError("InvalidInstanceID.NotFound"))
    github = FakeGitHub(runners=[runner_record("i-live")])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, github)["handler"]({}, None)
    assert result["orphans_cleaned"] == [], result
    assert github.deletes == [], github.deletes


def case_absolute_runner_lifetime_is_13h30m():
    """The one number a reader of this fleet needs, pinned so it cannot drift.

    12h soft cap + 90m grace. The cleanup Lambda polls every 5 minutes, so the
    observed maximum is this plus at most one poll interval.
    """
    module = cleanup(FakeEC2(), FakeGitHub())
    total = module["MAX_INSTANCE_AGE_HOURS"] * 60 + module["DRAIN_GRACE_MINUTES"]
    assert total == HARD_CEILING_MINUTES == 13 * 60 + 30, total


# --------------------------------------------------------------------------
# Cases: the lease phase - what GitHub's answer is allowed to decide
# --------------------------------------------------------------------------

def lease_poll(lease_minutes_ago=45, age_minutes=60, tags=None, runners=(),
               runners_error=False, runners_total=None, ssm=None,
               instance_id="i-lease", omit_runners_total=False, create_tags_error=None,
               create_tags_reject_keys=None, runner_payloads=None, dynamodb=None,
               recheck=None):
    """One cleanup poll over a single running runner UNDER the soft cap.

    The lease is what is under test, so the instance is deliberately young
    enough that age_policy() answers KEEP and every verdict below comes from
    the lease phase. `lease_minutes_ago` is how long ago the lease expired.
    """
    all_tags = {"LeaseExpires": (NOW - timedelta(minutes=lease_minutes_ago)).isoformat()}
    all_tags.update(tags or {})
    ec2 = FakeEC2([instance(instance_id, "c7g.metal", "running", age_minutes,
                            arch="arm64", tags=all_tags)],
                  create_tags_error=create_tags_error,
                  create_tags_reject_keys=create_tags_reject_keys)
    github = FakeGitHub(runners=list(runners), runners_error=runners_error,
                        runners_total=runners_total, omit_runners_total=omit_runners_total,
                        runner_payloads=runner_payloads, recheck=recheck)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = cleanup(ec2, github, ssm=ssm, dynamodb=dynamodb)["handler"]({}, None)
    return result, ec2, github, buf.getvalue()


def case_a_busy_runner_survives_a_github_outage_past_its_lease():
    """ejc3/aws#45: an unread roster is not evidence that a runner is idle.

    The lease made a single blip survivable and an OUTAGE fatal: once GitHub
    had been unreadable for longer than the remaining lease, every runner took
    the idle path, its lease was allowed to expire, and it was terminated
    mid-job while still under the soft cap. On GitHub that reads as "The
    self-hosted runner lost communication with the server", which is
    indistinguishable from a spot reclaim (ejc3/fcvm#884).
    """
    result, ec2, _, _ = lease_poll(
        lease_minutes_ago=45, runners_error=True,
        tags={"RunnerSeenAt": (NOW - timedelta(minutes=50)).isoformat()})
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["expired"] == [], result
    assert result["held"] == ["i-lease"], result
    # HELD, not renewed. Renewing on an unread roster would make a wedged host
    # immortal, which is the bound ejc3/fcvm#871 needs; the lease stays where it
    # is and the age ceiling remains the thing that ends this instance.
    lease_writes = [kw for kw in ec2.ops("create_tags")
                    if any(t["Key"] == "LeaseExpires" for t in kw["Tags"])]
    assert lease_writes == [], lease_writes


def case_an_idle_runner_past_its_lease_is_still_terminated():
    """Scale-down itself, which the fix above must not disable.

    GitHub answered and reported busy=false. That is a verdict about this
    runner, so the lease is allowed to lapse and the instance goes.
    """
    result, ec2, _, _ = lease_poll(runners=[runner_record("i-lease", busy=False)])
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result
    assert result["held"] == [], result


def case_a_runner_that_never_registered_still_dies_at_its_lease():
    """A box that booted and never joined must not be held to the ceiling.

    user_data registers only when the IPv6 gate passes AND the PAT reads back
    from SSM, so an instance that stays `running` and never registers is a
    designed-for outcome, not a hypothetical. Nothing else reaps it: phase 5
    only walks `pending`, and the age phase would leave it running for 13h30m.
    The lease is what kills it, and GitHub listing other runners while never
    having listed this one is a real answer about it.
    """
    result, ec2, _, _ = lease_poll(runners=[runner_record("i-other")])
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result


def case_an_initial_lease_that_ec2_refused_is_reported_as_held():
    """An instance with no lease tag whose CreateTags failed still has no lease.

    The poll result is what the alarm and the operator read. Reporting nothing
    for this instance says the sweep handled it; it did not, the lease tag is
    still absent, and the next poll has to try again. `held` is what that is.
    """
    ec2 = FakeEC2([instance("i-lease", "c7g.metal", "running", 60, arch="arm64", tags={})],
                  create_tags_error=OSError("CreateTags throttled"))
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub(
            runners=[runner_record("i-lease", busy=False)]))["handler"]({}, None)
    assert result["held"] == ["i-lease"], result
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["expired"] == [], result
    lease_tags = [t for i in ec2.instances for t in i.get("Tags", [])
                  if t["Key"] == "LeaseExpires"]
    assert lease_tags == [], lease_tags


def case_a_registered_runner_missing_from_a_readable_roster_holds_its_lease():
    """Seen before, absent now: one of the two explanations is a live job.

    A roster we could read is authoritative about REGISTRATION. It is not
    authoritative about a box that was registered on the previous poll: a real
    deregistration and an answer that dropped records look identical from here.
    Hold the lease and let the ceiling bound it.
    """
    result, ec2, _, _ = lease_poll(
        runners=[runner_record("i-other")],
        tags={"RunnerSeenAt": (NOW - timedelta(minutes=6)).isoformat()})
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["held"] == ["i-lease"], result


def case_a_truncated_roster_cannot_expire_a_lease():
    """A short page reads exactly like "this runner is not registered".

    GitHub reports total_count beside the page, so a read that came back short
    is detectable rather than silently partial. Detect it and the whole roster
    is unread; miss it and truncation terminates whichever runners fell off the
    end - the fail-open of ejc3/aws#45 arriving through pagination instead of
    through an exception.
    """
    result, ec2, _, _ = lease_poll(runners=[runner_record("i-other")], runners_total=7)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["held"] == ["i-lease"], result


def case_a_missing_pat_is_not_evidence_that_a_runner_is_idle():
    """No PAT means no answer, not "nothing is registered".

    get_github_pat() returns None for a missing or placeholder parameter, and
    the roster was then skipped entirely and treated as empty - so an SSM
    problem, or a rotated-out PAT, reaped the whole fleet an hour later.
    """
    result, ec2, _, _ = lease_poll(ssm=FakeSSM(pat="placeholder"))
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["held"] == ["i-lease"], result


def case_a_record_with_no_busy_flag_is_not_read_as_idle():
    """`.get('busy', False)` read a missing key as "holds no job"."""
    result, ec2, _, _ = lease_poll(
        runners=[{"id": 5, "name": "runner-i-lease", "status": "online"}])
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["held"] == ["i-lease"], result


def case_a_sustained_outage_says_how_long_the_runner_has_been_unobserved():
    """A poll that decides nothing must still say that, and for how long.

    Holding leases silently turns an outage into an absence of log lines, which
    is the same state as a healthy quiet poll. The line carries the duration so
    a blip and a three-hour outage are distinguishable in CloudWatch.
    """
    result, _, _, out = lease_poll(
        runners_error=True,
        tags={"RunnerSeenAt": (NOW - timedelta(hours=3)).isoformat()})
    assert "180m" in out, out
    assert result["held"] == ["i-lease"], result


def case_the_roster_answer_is_recorded_on_the_instance():
    """Two polls: the second has to remember what the first was told.

    The whole distinction between "never joined" and "was here and vanished"
    rests on this tag reaching the instance, so this drives two real polls
    against one EC2 rather than hand-placing the tag and asserting on it.
    """
    inst = instance("i-lease", "c7g.metal", "running", 60, arch="arm64",
                    tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})
    ec2 = FakeEC2([inst])
    # Queued arm64 work keeps the idle sweep off this runner, which would otherwise
    # end an idle registration with nothing queued before the second poll.
    with contextlib.redirect_stdout(io.StringIO()):
        first = cleanup(ec2, FakeGitHub(
            runners=[runner_record("i-lease", busy=False)],
            runs=[run(7001, "in_progress")],
            jobs={7001: [job("queued", "arm64")]}))["handler"]({}, None)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    tags = {t["Key"]: t["Value"] for t in inst["Tags"]}
    assert tags.get("RunnerSeenAt") == NOW.isoformat(), tags
    assert first["held"] == [], first

    # The clock is frozen, so the hour that would pass between the two polls is
    # applied to the lease instead: this is the same instance, one lease later.
    tags["LeaseExpires"] = (NOW - timedelta(minutes=45)).isoformat()
    inst["Tags"] = [{"Key": k, "Value": v} for k, v in tags.items()]

    with contextlib.redirect_stdout(io.StringIO()):
        second = cleanup(ec2, FakeGitHub(
            runners=[runner_record("i-other")]))["handler"]({}, None)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert second["held"] == ["i-lease"], second


def case_a_roster_of_exactly_the_page_limit_is_still_a_complete_read():
    """Ten full pages that add up to GitHub's own total_count are a complete read.

    The reader ended on a short page or on the page limit, and only the first
    counted as finishing. A roster of exactly ROSTER_PAGE_LIMIT full pages fell
    into the for/else and was reported unread, which held every lease in the
    fleet on an answer that was complete. Reaching total_count ends the read.
    """
    roster = [{"id": n, "name": f"runner-i-other{n}", "busy": False, "status": "online"}
              for n in range(1, 1001)]
    result, ec2, github, _ = lease_poll(runners=roster)
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result
    # Ten pages per pass, and get_runners() makes two passes.
    reads = [url for url in github.requests if "/actions/runners?" in url]
    assert len(reads) == 20, reads


def case_the_webhook_accepts_a_complete_roster_at_the_page_limit():
    """The launch-side reader finishes on the same count proof at its page limit."""
    roster = [{"id": n, "name": f"runner-i-live{n}", "busy": False,
               "status": "online"} for n in range(1, 1001)]
    github = FakeGitHub(runners=roster)
    names = webhook(FakeEC2(), github=github)["get_online_runner_names"]()
    assert names == {r["name"] for r in roster}, names
    reads = [url for url in github.requests if "/actions/runners?" in url]
    assert len(reads) == 10, reads


def case_an_unusable_runner_identity_makes_the_roster_unread():
    """A name needs text and an id needs to be a positive, non-bool integer.

    Every action on a runner formats its id into a URL, and `True` is an int
    to isinstance(). A record with any of these identities held the lease on
    the old check only when the field was None; the rest passed as usable.
    """
    invalid = [
        {"id": 7, "name": ""},
        {"id": 7, "name": "   "},
        {"id": True, "name": "runner-i-lease"},
        {"id": False, "name": "runner-i-lease"},
        {"id": 0, "name": "runner-i-lease"},
        {"id": -1, "name": "runner-i-lease"},
        {"id": 7.0, "name": "runner-i-lease"},
        {"id": "7", "name": "runner-i-lease"},
    ]
    for identity in invalid:
        record = {**identity, "busy": False, "status": "online"}
        result, ec2, github, _ = lease_poll(runners=[record])
        assert still_running(ec2) == ["i-lease"], (identity, still_running(ec2))
        assert result["held"] == ["i-lease"], (identity, result)
        assert github.deletes == [], (identity, github.deletes)


def case_a_roster_that_changes_between_reads_cannot_expire_a_lease():
    """Two complete reads that disagree are a roster that was moving.

    The first pass lists one runner and adds up to its total_count; the
    second lists two. One pass alone was accepted and the lease of the runner
    the first pass did not list expired on it.
    """
    other = runner_record("i-other", runner_id=1)
    target = runner_record("i-lease", runner_id=2)
    payloads = [
        {"total_count": 1, "runners": [other]},
        {"total_count": 2, "runners": [other, target]},
    ]
    result, ec2, github, _ = lease_poll(runners=[other, target], runner_payloads=payloads)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    reads = [url for url in github.requests if "/actions/runners?" in url]
    assert len(reads) == 2, reads


def case_a_total_count_that_moves_between_pages_makes_the_roster_unread():
    """A count that differs from one page to the next is a roster that changed mid-read.

    Only the between-page comparison can catch this fixture. The pages never
    hold more records than the count they claim, so the overflow check passes
    on every one of them, and the read adds up to the LAST count reported and
    passes the completeness check too. Reading `total = reported` on every
    page, as this used to, accepts all three pages and reports a complete
    roster that is missing whatever the shrinking count dropped.

    Both passes are served, so the check under test is the only thing holding
    the lease: read_roster_once() returning a short second pass would hold it
    whatever the per-page checks did.
    """
    records = [runner_record(f"i-other-{n}", runner_id=n + 1) for n in range(250)]
    payloads = [
        {"total_count": 300, "runners": records[:100]},
        {"total_count": 250, "runners": records[100:200]},
        {"total_count": 250, "runners": records[200:]},
    ]
    result, ec2, _, _ = lease_poll(runners=records, runner_payloads=payloads * 2)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result


def case_more_records_than_total_count_makes_the_roster_unread():
    """A page holding more records than GitHub's own count is not a complete read.

    The completeness check after the loop is `collected < total`, so a read
    that came back with MORE than total_count passes it. That is a roster
    whose count and contents disagree, and treating it as authoritative lets
    it expire the lease of any instance it does not list.
    """
    result, ec2, _, _ = lease_poll(
        runners=[runner_record(f"i-other-{n}", runner_id=n + 1) for n in range(100)],
        runners_total=50)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["expired"] == [], result
    assert result["held"] == ["i-lease"], result


def case_a_duplicate_across_pages_makes_the_roster_unread():
    """A repeated name or id is a page boundary that shifted under the read.

    The record it displaced is missing from an answer that still adds up to
    total_count, so the count check passes and the missing runner reads as
    absent. Repeated by both fields, by name only and by id only.
    """
    first = [runner_record(f"i-other-{n}", runner_id=n + 1) for n in range(100)]
    repeats = [
        first[-1],
        {**first[-1], "name": "runner-i-different-name"},
        {**first[-1], "id": 1001},
    ]
    for repeated in repeats:
        # Both passes served. With only the two pages, the second pass reads
        # one short page and the read is held by the completeness check
        # instead of by the identity check this case is about.
        result, ec2, _, _ = lease_poll(runners=first, runner_payloads=[
            {"total_count": 101, "runners": first},
            {"total_count": 101, "runners": [repeated]},
        ] * 2)
        assert still_running(ec2) == ["i-lease"], (repeated, still_running(ec2))
        assert result["held"] == ["i-lease"], (repeated, result)


def case_a_repeated_name_degrades_the_webhook_to_the_instance_count():
    """The launch-side reader, same defect class: a repeated record hides a displaced one.

    A full first page and a second page that repeats its last record add up
    to total_count, so the count check passes. The fourth live runner is the
    record the repeat displaced; unseen, it dropped `counted` to three and
    metal was launched into a full pool.
    """
    live = [{"id": n + 1, "name": f"runner-i-live{n}", "status": "online", "busy": True}
            for n in range(3)]
    filler = [{"id": 100 + n, "name": f"runner-i-fill{n}", "status": "online", "busy": True}
              for n in range(97)]
    result, ec2 = webhook_capacity_poll(live, runner_payloads=[
        {"total_count": 101, "runners": live + filler},
        {"total_count": 101, "runners": [live[2]]},
    ])
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "Max x86_64 runners (4) reached", result


def case_a_total_count_that_moves_between_pages_degrades_the_webhook():
    """The launch-side reader, same fixture: only the between-page check catches it.

    Every page holds fewer records than the count it reports, and the read
    adds up to the last count, so the overflow check and the completeness
    check both pass. Accepted, the roster names none of the four live
    instances, `counted` falls to zero and metal is launched into a full pool.
    """
    records = [{"id": n + 1, "name": f"runner-i-other-{n}", "status": "online", "busy": True}
               for n in range(250)]
    result, ec2 = webhook_capacity_poll(records, runner_payloads=[
        {"total_count": 300, "runners": records[:100]},
        {"total_count": 250, "runners": records[100:200]},
        {"total_count": 250, "runners": records[200:]},
    ])
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "Max x86_64 runners (4) reached", result


def case_more_records_than_total_count_degrades_the_webhook():
    """A page holding more records than total_count is not a readable roster either."""
    records = [{"id": n + 1, "name": f"runner-i-other-{n}", "status": "online", "busy": True}
               for n in range(100)]
    result, ec2 = webhook_capacity_poll(records, runners_total=50)
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "Max x86_64 runners (4) reached", result


def case_every_ceiling_terminate_precedes_every_optional_tag_write():
    """No instance in the fleet is written to before every ceiling has been applied.

    A younger instance is listed first and needs both the seen stamp and a
    lease renewal. Either write can stall for the rest of the budget, and the
    older instance later in the response must already be gone by then.
    Ordering per instance did not cover this: the older one had not been
    reached when the younger one's writes ran.
    """
    journal = []
    ec2 = FakeEC2([
        instance("i-young", "c7g.metal", "running", 60, arch="arm64",
                 tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()}),
        instance("i-aged", "c7g.metal", "running", HARD_CEILING_MINUTES + 5,
                 arch="arm64",
                 tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()}),
    ], journal=journal)
    github = FakeGitHub(runners=[runner_record("i-young", runner_id=1),
                                 runner_record("i-aged", runner_id=2)], journal=journal)
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, github)["handler"]({}, None)
    assert result["hard_killed"] == ["i-aged"], result
    assert result["renewed"] == ["i-young"], result
    kill = journal.index("ec2:terminate:i-aged")
    tag_writes = [i for i, e in enumerate(journal) if e.startswith("ec2:create_tags:")]
    assert tag_writes, journal
    assert all(kill < i for i in tag_writes), journal


def case_every_ceiling_terminate_precedes_the_pat_read_and_the_roster():
    """The SSM read and the roster pages are optional to a launch-time-only bound.

    Both can stall (SSM at boto3's retried read timeout, GitHub at ten pages
    of a 10-second call each), so both come after every ceiling termination.
    """
    journal = []
    ec2 = FakeEC2([
        instance("i-aged-a", "c7g.metal", "running", HARD_CEILING_MINUTES + 5,
                 arch="arm64",
                 tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()}),
        instance("i-aged-b", "c7g.metal", "running", HARD_CEILING_MINUTES + 10,
                 arch="arm64",
                 tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()}),
    ], journal=journal)
    github = FakeGitHub(runners=[runner_record("i-aged-a", runner_id=1),
                                 runner_record("i-aged-b", runner_id=2)], journal=journal)
    ssm = FakeSSM(journal=journal)
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, github, ssm=ssm)["handler"]({}, None)
    assert sorted(result["hard_killed"]) == ["i-aged-a", "i-aged-b"], result
    kills = [i for i, e in enumerate(journal) if e.startswith("ec2:terminate:i-aged-")]
    assert len(kills) == 2, journal
    optional = [i for i, e in enumerate(journal)
                if e.startswith("ssm:") or e.startswith("github:GET:")]
    assert optional, journal
    assert all(kill < i for kill in kills for i in optional), journal


def case_the_pat_value_is_never_logged():
    """Not even a prefix of the credential belongs in CloudWatch."""
    secret = "ghp_super_secret_value"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cleanup(FakeEC2(), FakeGitHub(), ssm=FakeSSM(pat=secret))["handler"]({}, None)
    assert secret not in buf.getvalue(), buf.getvalue()
    assert secret[:10] not in buf.getvalue(), buf.getvalue()


def case_a_rejected_renewal_write_is_not_reported_as_a_renewal():
    """`renewed` names leases EC2 accepted, not leases the poll meant to extend."""
    result, ec2, _, _ = lease_poll(runners=[runner_record("i-lease", busy=True)],
                                   create_tags_error=OSError("CreateTags unavailable"))
    assert result["renewed"] == [], result
    assert result["held"] == ["i-lease"], result
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    tags = {t["Key"]: t["Value"] for t in ec2.instances[0]["Tags"]}
    assert tags["LeaseExpires"] == (NOW - timedelta(minutes=45)).isoformat(), tags


def case_lease_expiry_rechecks_the_runner_before_termination():
    """A job handed out after the roster snapshot survives the lease.

    The roster read at the top of the poll says idle; the runner picked up a
    job in the seconds since. The expired lease terminated on the snapshot.
    """
    result, ec2, _, _ = lease_poll(
        runners=[runner_record("i-lease", busy=False)],
        recheck={77: runner_record("i-lease", busy=True)})
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["expired"] == [], result
    assert result["held"] == ["i-lease"], result


def case_a_lease_expiry_recheck_that_answers_for_another_runner_holds():
    """GET /runners/{id} answering with a different name is not this runner."""
    result, ec2, _, _ = lease_poll(
        runners=[runner_record("i-lease", busy=False)],
        recheck={77: {"id": 77, "name": "runner-i-other", "busy": False, "status": "online"}})
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result


def case_a_protocol_box_that_never_claimed_registration_dies_at_its_lease():
    """The ddb-v1 form of the never-registered case, reaped through the claim.

    No row means bootstrap never got as far as registering. Cleanup creates
    the `reaping` row first, so a bootstrap that is about to register finds
    the row taken and refuses to start the service, and only then terminates.
    """
    dynamodb = FakeDynamoDB()
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"},
        runners=[runner_record("i-other")], dynamodb=dynamodb)
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result
    claims = dynamodb.ops("put_item")
    assert len(claims) == 1, claims
    assert claims[0]["ConditionExpression"] == "attribute_not_exists(InstanceArn)", claims
    assert dynamodb.items[instance_arn("i-lease")] == reaping_item()


def case_a_lost_registration_row_cannot_reap_a_runner_that_did_register():
    """An absent row is proof of "never registered" only while nothing contradicts it.

    The row is the only registration evidence ddb-v1 writes, and nothing in the
    protocol deletes one, so cleanup reads absence as "bootstrap never got that
    far". That inference fails the moment a row is lost rather than never
    written: replacing the table (a rename, a hash_key change, a bad import) or
    deleting one item leaves a registered, busy runner with no row, and the
    no-row branch then claims `reaping` and terminates it at its next lease
    expiry, without deregistering it. The signals ejc3/aws#46 established say
    the opposite about the same instance: the roster lists the runner, a
    RunnerSeenAt stamp records that some poll saw it, or the lease is later
    than the launcher's initial one. Any of them makes the missing row a lost
    row, and the instance is held to the ceiling.
    """
    seen = (NOW - timedelta(minutes=6)).isoformat()
    ddb = {"RunnerRegistrationProtocol": "ddb-v1"}
    signals = [
        # The roster lists this runner right now, busy and online.
        ("on the roster", dict(ddb), [runner_record("i-lease")], 60, 45),
        # Absent from a readable roster, but stamped by an earlier poll.
        ("seen before", dict(ddb, RunnerSeenAt=seen), [runner_record("i-other")], 60, 45),
        # No stamp, but the lease sits past launch + LEASE_DURATION_MINUTES, so
        # some poll renewed it on a busy answer.
        ("lease renewed", dict(ddb), [runner_record("i-other")], 130, 5),
    ]
    for label, tags, runners, age_minutes, lease_minutes_ago in signals:
        dynamodb = FakeDynamoDB()
        result, ec2, _, _ = lease_poll(
            tags=tags, runners=runners, dynamodb=dynamodb,
            age_minutes=age_minutes, lease_minutes_ago=lease_minutes_ago)
        assert still_running(ec2) == ["i-lease"], (label, still_running(ec2))
        assert terminated_ids(ec2) == [], (label, terminated_ids(ec2))
        assert result["expired"] == [], (label, result)
        assert result["held"] == ["i-lease"], (label, result)
        # No claim written: the row is missing, not this Lambda's to take.
        assert dynamodb.ops("put_item") == [], (label, dynamodb.ops("put_item"))


def case_a_lost_registration_row_beside_a_reaping_claim_still_holds():
    """The same rule after a claim: a reaping row does not outrank the roster.

    A `reaping` row is a claim an earlier poll won, and the retry path
    terminates on it. If GitHub now lists that runner, the claim was won
    against a bootstrap that had already registered, so the terminate waits
    for the roster to stop listing it or for the ceiling.
    """
    dynamodb = FakeDynamoDB([reaping_item()])
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"},
        runners=[runner_record("i-lease")], dynamodb=dynamodb)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["expired"] == [], result
    assert result["held"] == ["i-lease"], result


def case_a_protocol_box_is_held_until_its_lease_expires():
    """Cleanup does not race a bootstrap that is still inside its lease."""
    dynamodb = FakeDynamoDB()
    result, ec2, _, _ = lease_poll(
        age_minutes=30, lease_minutes_ago=-5,
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[], dynamodb=dynamodb)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert dynamodb.ops("put_item") == [], dynamodb.ops("put_item")


def case_a_registered_row_is_read_by_id_when_the_roster_omits_it():
    """The row's runner id outranks absence from the roster.

    Under the legacy rule this instance holds (its lease was renewed). With a
    row, cleanup asks GitHub about that exact id instead and renews on the
    answer.
    """
    exact = runner_record("i-lease", busy=True, runner_id=77)
    result, ec2, _, _ = lease_poll(
        age_minutes=70, lease_minutes_ago=5,
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[],
        dynamodb=FakeDynamoDB([registered_item()]), recheck={77: exact})
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["renewed"] == ["i-lease"], result
    assert result["held"] == [], result


def case_a_registered_row_whose_runner_reads_idle_expires_the_lease():
    """Positive evidence from the exact read is acted on: idle and expired goes."""
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[],
        dynamodb=FakeDynamoDB([registered_item()]),
        recheck={77: runner_record("i-lease", busy=False)})
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result


def case_a_registered_row_whose_lookup_fails_holds():
    """A 404 or a transport error on the exact read is absence of evidence."""
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[],
        dynamodb=FakeDynamoDB([registered_item()]), recheck={77: None})
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result


def case_a_registered_row_whose_lookup_names_another_runner_holds():
    """A reused or malformed runner id is not evidence about this instance."""
    mismatches = [
        {"id": 78, "name": "runner-i-lease", "busy": False, "status": "online"},
        {"id": 77, "name": "runner-i-other", "busy": False, "status": "online"},
        {"id": True, "name": "runner-i-lease", "busy": False, "status": "online"},
    ]
    for exact in mismatches:
        result, ec2, _, _ = lease_poll(
            tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[],
            dynamodb=FakeDynamoDB([registered_item()]), recheck={77: exact})
        assert still_running(ec2) == ["i-lease"], (exact, still_running(ec2))
        assert result["held"] == ["i-lease"], (exact, result)


def case_a_malformed_registration_row_holds():
    """A row that does not describe this instance decides nothing."""
    rows = []
    bad_id = registered_item()
    bad_id["RunnerId"] = {"N": "not-an-integer"}
    rows.append(bad_id)
    bad_name = registered_item(runner_name="runner-i-other")
    rows.append(bad_name)
    bad_state = registered_item()
    bad_state["State"] = {"S": "pending"}
    rows.append(bad_state)
    other = registered_item("i-other")
    other["InstanceArn"] = {"S": instance_arn("i-lease")}
    rows.append(other)
    # A `reaping` row is a claim, and a claim with no ReapingAt is not one this
    # Lambda can show it made. Read as a claim, it terminates the instance.
    undated = reaping_item()
    del undated["ReapingAt"]
    rows.append(undated)
    for row in rows:
        dynamodb = FakeDynamoDB([row])
        result, ec2, _, _ = lease_poll(
            tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[], dynamodb=dynamodb)
        assert still_running(ec2) == ["i-lease"], (row, still_running(ec2))
        assert result["held"] == ["i-lease"], (row, result)
        assert dynamodb.ops("put_item") == [], (row, dynamodb.ops("put_item"))


def case_a_registration_row_that_describes_another_instance_renews_nothing():
    """The row's identity fields decide whose GitHub answer this lease is read from.

    Each row here would read as a live registration if its identity were not
    checked, and GitHub answers busy and online for the id it carries: an
    accepted row renews THIS instance's lease on evidence about a different
    box. Refused, the row is unread, and unread holds. The lease-expiry
    recheck cannot stand in for these checks: it asks about the instance's own
    runner name, so it never sees a row that renewed the lease before it.
    """
    wrong_instance_id = registered_item()
    wrong_instance_id["InstanceId"] = {"S": "i-other"}
    wrong_arn = registered_item()
    wrong_arn["InstanceArn"] = {"S": instance_arn("i-other")}
    here = runner_record("i-lease", busy=True, runner_id=77)
    there = {"id": 77, "name": "runner-i-other", "busy": True, "status": "online"}
    rows = [
        ("InstanceId names another instance", wrong_instance_id, here),
        ("InstanceArn names another instance", wrong_arn, here),
        ("RunnerName is another runner", registered_item(runner_name="runner-i-other"), there),
    ]
    for label, row, answer in rows:
        dynamodb = FakeDynamoDB()
        # Keyed by the instance under test whatever the row's own ARN says:
        # the key is what GetItem asks for, the attribute is what is checked.
        dynamodb.items[instance_arn("i-lease")] = row
        result, ec2, _, _ = lease_poll(
            age_minutes=70, lease_minutes_ago=5,
            tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[],
            dynamodb=dynamodb, recheck={77: answer})
        assert result["renewed"] == [], (label, result)
        assert result["held"] == ["i-lease"], (label, result)
        assert still_running(ec2) == ["i-lease"], (label, still_running(ec2))


def case_an_unreadable_registration_table_holds():
    """A throttled or unauthorised consistent read is not a missing row."""
    dynamodb = FakeDynamoDB(get_error=OSError("GetItem unavailable"))
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[], dynamodb=dynamodb)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert dynamodb.ops("put_item") == [], dynamodb.ops("put_item")


def case_a_missing_account_id_makes_every_registration_unread():
    """Without the account id no row can be addressed, and unread holds."""
    dynamodb = FakeDynamoDB()
    all_tags = {"LeaseExpires": (NOW - timedelta(minutes=45)).isoformat(),
                "RunnerRegistrationProtocol": "ddb-v1"}
    ec2 = FakeEC2([instance("i-lease", "c7g.metal", "running", 60, arch="arm64", tags=all_tags)])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub(runners=[]), dynamodb=dynamodb,
                         env={"RUNNER_ACCOUNT_ID": ""})["handler"]({}, None)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert registration_calls(dynamodb) == [], dynamodb.calls


def case_a_reaping_claim_that_did_not_land_holds():
    """A rejected PutItem with no row behind it is a claim not made."""
    dynamodb = FakeDynamoDB(put_error=OSError("PutItem throttled"))
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[], dynamodb=dynamodb)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert registration_items(dynamodb) == {}, dynamodb.items


def case_a_reaping_claim_whose_answer_was_lost_is_resolved_by_a_consistent_read():
    """A PutItem that landed and then timed out is found by reading the row."""
    dynamodb = FakeDynamoDB(put_error=OSError("response lost"), write_then_error=True)
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[], dynamodb=dynamodb)
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result
    assert dynamodb.items[instance_arn("i-lease")] == reaping_item()


def case_an_existing_reaping_row_retries_a_failed_terminate():
    """A claim won on an earlier poll is still the claim; no second write."""
    dynamodb = FakeDynamoDB([reaping_item()])
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[], dynamodb=dynamodb)
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result
    assert dynamodb.ops("put_item") == [], dynamodb.ops("put_item")


def case_a_bootstrap_that_registers_between_the_read_and_the_claim_wins():
    """ConditionalCheckFailedException is bootstrap winning, not an error to retry."""
    dynamodb = FakeDynamoDB(concurrent_item=registered_item())
    result, ec2, _, _ = lease_poll(
        tags={"RunnerRegistrationProtocol": "ddb-v1"}, runners=[],
        dynamodb=dynamodb, recheck={77: None})
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert len(dynamodb.ops("put_item")) == 1, dynamodb.ops("put_item")
    assert dynamodb.items[instance_arn("i-lease")] == registered_item()


def case_a_protocol_husk_beside_a_held_legacy_runner():
    """One poll, one held legacy box and one ddb-v1 husk reaped through its claim."""
    expired = (NOW - timedelta(minutes=45)).isoformat()
    ec2 = FakeEC2([
        instance("i-live", "c7g.metal", "running", 60, arch="arm64",
                 tags={"LeaseExpires": expired,
                       "RunnerSeenAt": (NOW - timedelta(minutes=6)).isoformat()}),
        instance("i-husk", "c7g.metal", "running", 60, arch="arm64",
                 tags={"LeaseExpires": expired, "RunnerRegistrationProtocol": "ddb-v1"}),
    ])
    dynamodb = FakeDynamoDB()
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub(runners=[runner_record("i-other")]),
                         dynamodb=dynamodb)["handler"]({}, None)
    assert still_running(ec2) == ["i-live"], still_running(ec2)
    assert terminated_ids(ec2) == ["i-husk"], terminated_ids(ec2)
    assert result["held"] == ["i-live"], result
    assert result["expired"] == ["i-husk"], result
    assert dynamodb.items[instance_arn("i-husk")] == reaping_item("i-husk")


def case_an_unreadable_registration_table_does_not_suppress_the_ceiling():
    """The ceiling is derived from launch time alone; DynamoDB is not consulted."""
    dynamodb = FakeDynamoDB(get_error=OSError("GetItem unavailable"))
    ec2 = FakeEC2([instance("i-aged", "c7g.metal", "running", HARD_CEILING_MINUTES + 5,
                            arch="arm64",
                            tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat(),
                                  "RunnerRegistrationProtocol": "ddb-v1"})])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub(runners=[]), dynamodb=dynamodb)["handler"]({}, None)
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result
    assert registration_calls(dynamodb) == [], dynamodb.calls


def case_a_lost_registration_row_cannot_hold_an_instance_past_the_ceiling():
    """Holding a lost-row instance is a lease decision, and the ceiling is not one.

    Every signal that makes a missing row hold is present here at once: the
    row is gone, GitHub lists the runner busy and online, and the instance
    carries a RunnerSeenAt stamp. It is still terminated, by the pre-pass that
    reads nothing but InstanceId and LaunchTime and runs before the PAT, the
    roster and the table.
    """
    dynamodb = FakeDynamoDB()
    ec2 = FakeEC2([instance("i-aged", "c7g.metal", "running", HARD_CEILING_MINUTES + 5,
                            arch="arm64",
                            tags={"LeaseExpires": (NOW - timedelta(minutes=45)).isoformat(),
                                  "RunnerRegistrationProtocol": "ddb-v1",
                                  "RunnerSeenAt": (NOW - timedelta(minutes=6)).isoformat()})])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub(runners=[runner_record("i-aged")]),
                         dynamodb=dynamodb)["handler"]({}, None)
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result
    assert result["held"] == [], result
    assert registration_calls(dynamodb) == [], dynamodb.calls


def case_a_held_lease_does_not_shield_the_instance_beside_it():
    """The verdict is per instance, and one poll can hold one and reap another.

    This is the mixed answer the RunnerSeenAt tag exists for: a roster that
    lists neither box, one of which was registered a moment ago and one of
    which never registered at all. Holding both would leave a husk running to
    the 13h30m ceiling; reaping both is ejc3/aws#45.
    """
    expired = (NOW - timedelta(minutes=45)).isoformat()
    ec2 = FakeEC2([
        instance("i-live", "c7g.metal", "running", 60, arch="arm64",
                 tags={"LeaseExpires": expired,
                       "RunnerSeenAt": (NOW - timedelta(minutes=6)).isoformat()}),
        instance("i-husk", "c7g.metal", "running", 60, arch="arm64",
                 tags={"LeaseExpires": expired}),
    ])
    with contextlib.redirect_stdout(io.StringIO()):
        result = cleanup(ec2, FakeGitHub(runners=[runner_record("i-other")]))["handler"]({}, None)
    assert still_running(ec2) == ["i-live"], still_running(ec2)
    assert terminated_ids(ec2) == ["i-husk"], terminated_ids(ec2)
    assert result["held"] == ["i-live"], result
    assert result["expired"] == ["i-husk"], result


def case_a_held_runner_is_still_terminated_at_the_ceiling():
    """Holding a lease must not become a way to outlive the ceiling.

    The lease phase never sees an instance this old - the age policy answers
    first and its ceiling is derived from launch_time alone - but that ordering
    is the only thing making a held lease safe, so it is pinned here as well as
    at the age policy.
    """
    result, ec2, _, out = lease_poll(age_minutes=HARD_CEILING_MINUTES + 5,
                                     runners_error=True)
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-lease"], result
    assert result["held"] == [], result
    assert "HARD-CEILING KILL" in out, out


def case_a_listed_runner_with_no_id_holds_its_lease():
    """A record GitHub sent for THIS runner, minus its id, is not absence.

    get_runners() dropped any record without a usable name or id and still
    counted it toward total_count, so the read passed the completeness check
    and simply did not list the runner. For an instance without RunnerSeenAt,
    which is every instance on the first poll after that tag ships, that is
    the never-registered EXPIRE verdict, and an expired lease terminates it:
    a working runner destroyed on a field GitHub did not send. The roster is
    unread instead, the lease is held, and the ceiling stays the bound.
    """
    result, ec2, _, out = lease_poll(
        runners=[{"id": None, "name": "runner-i-lease", "busy": True, "status": "online"}])
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert result["held"] == ["i-lease"], result
    assert result["expired"] == [], result
    assert "ROSTER UNREAD" in out, out


def case_a_nameless_runner_record_makes_the_roster_unread():
    """A record with no name could be any instance's, so no runner is absent for sure.

    Dropping it and keeping the rest is a roster that omits one runner without
    saying which. Every instance without RunnerSeenAt then reads as never
    registered, and the one whose lease has lapsed is terminated.
    """
    result, ec2, _, out = lease_poll(
        runners=[{"id": 5, "name": None, "busy": True, "status": "online"},
                 runner_record("i-other")])
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert "ROSTER UNREAD" in out, out


def case_a_malformed_roster_does_not_suppress_the_ceiling():
    """Unread on a bad record must not become a way past 13h30m.

    The same shape as case_a_held_runner_is_still_terminated_at_the_ceiling,
    with the roster unread for a record it cannot represent rather than for
    an exception. The ROSTER UNREAD line is asserted so this case is known to
    have taken that path and not a readable roster.
    """
    result, ec2, _, out = age_poll(
        HARD_CEILING_MINUTES + 5,
        runners=[{"id": None, "name": "runner-i-aged", "busy": True, "status": "online"}])
    assert "ROSTER UNREAD" in out, out
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert still_running(ec2) == [], still_running(ec2)
    assert result["hard_killed"] == ["i-aged"], result
    assert result["held"] == [], result
    assert "HARD-CEILING KILL" in out, out


def case_a_busy_record_with_no_status_holds_its_lease():
    """busy=true with no status is a missing field, not the wedged host.

    The online qualifier on a busy record exists for a host that wedges
    mid-job: it keeps its job, reports busy=true and goes OFFLINE, and
    renewing on that made it immortal (ejc3/fcvm#871). A record with no
    status at all took that same EXPIRE path, so a working runner whose
    record arrived without the field was terminated at its lease. Held
    instead: not renewed, so the ceiling still bounds a wedge, and not
    expired on a field GitHub did not send.
    """
    result, ec2, _, _ = lease_poll(
        runners=[{"id": 5, "name": "runner-i-lease", "busy": True}])
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert result["renewed"] == [], result
    lease_writes = [kw for kw in ec2.ops("create_tags")
                    if any(t["Key"] == "LeaseExpires" for t in kw["Tags"])]
    assert lease_writes == [], lease_writes


def case_a_busy_but_offline_runner_still_expires():
    """The wedged host of ejc3/fcvm#871: an explicit offline still lets the lease lapse."""
    result, ec2, _, _ = lease_poll(
        runners=[runner_record("i-lease", busy=True, status="offline")])
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result
    assert result["held"] == [], result


def case_an_unreadable_total_count_makes_the_roster_unread():
    """A total_count the completeness check cannot compare must block, not pass.

    The check was `isinstance(total, int) and collected < total`, so a
    total_count GitHub sent as anything but an integer skipped the comparison
    and the read was accepted as complete on the page-size heuristic alone.
    """
    result, ec2, _, out = lease_poll(runners=[runner_record("i-other")], runners_total="7")
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert "ROSTER UNREAD" in out, out

def case_a_roster_without_total_count_is_unread():
    """No total_count is a completeness check with nothing to compare against.

    A response that omits the key left `total` as None and the read was
    accepted as complete on the page-size heuristic alone, the same hole a
    non-integer total_count opened. A short array with no total then reads
    as "that runner is not registered".
    """
    result, ec2, _, out = lease_poll(runners=[runner_record("i-other")], omit_runners_total=True)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert "ROSTER UNREAD" in out, out


def case_a_renewed_lease_is_proof_the_runner_once_registered():
    """A LeaseExpires past the launcher's initial expiry can only come from RENEW.

    The launcher stamps LeaseExpires at request time plus LEASE_DURATION_MINUTES,
    before RunInstances, so it is always earlier than launch_time plus that
    duration. Anything later was written by renew_lease(), which only runs
    when GitHub listed the runner online and busy. That is registration
    evidence the RunnerSeenAt stamp does not depend on: it is there for every
    instance that was busy before the tag shipped, and for one whose stamp
    write failed. Here the instance is 3h old with a lease that expired 45m
    ago, so the lease was renewed at launch+135m; absent from a readable
    roster, it is held rather than read as a box that never joined.
    """
    result, ec2, _, _ = lease_poll(age_minutes=180, lease_minutes_ago=45,
                                   runners=[runner_record("i-other")])
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert result["held"] == ["i-lease"], result
    assert result["expired"] == [], result


def case_a_never_registered_box_with_an_old_initial_lease_still_dies():
    """The evidence above must not over-reach: an initial lease is not a renewal.

    Same age as the case above, but LeaseExpires is exactly the launcher's
    initial value (launch + 60m), so nothing ever renewed it, and a readable
    roster that omits the runner is the real answer about it.
    """
    result, ec2, _, _ = lease_poll(age_minutes=180, lease_minutes_ago=120,
                                   runners=[runner_record("i-other")])
    assert terminated_ids(ec2) == ["i-lease"], terminated_ids(ec2)
    assert result["expired"] == ["i-lease"], result


def case_a_failed_seen_stamp_cannot_turn_a_renewed_runner_into_a_husk():
    """Two polls, with the standalone RunnerSeenAt write failing on the first.

    Poll one lists the runner busy and online: its lease is renewed and the
    seen stamp is attempted and rejected, and the error is swallowed. Poll two
    reads a roster that omits the runner, one lease later. With only the tag
    as evidence the instance is indistinguishable from a box that never
    joined, and its expired lease terminates a runner that was working an
    hour ago. The renewal itself has to carry the proof.
    """
    inst = instance("i-lease", "c7g.metal", "running", 180, arch="arm64",
                    tags={"LeaseExpires": (NOW + timedelta(minutes=30)).isoformat()})
    ec2 = FakeEC2([inst], create_tags_error=OSError("CreateTags throttled"),
                  create_tags_reject_keys={"RunnerSeenAt"})
    with contextlib.redirect_stdout(io.StringIO()):
        first = cleanup(ec2, FakeGitHub(runners=[runner_record("i-lease")]))["handler"]({}, None)
    assert first["renewed"] == ["i-lease"], first

    # The clock is frozen, so the hour between the polls is applied to the
    # lease: expired 45m ago, which is launch+135m, later than any initial lease.
    tags = {t["Key"]: t["Value"] for t in inst["Tags"]}
    tags["LeaseExpires"] = (NOW - timedelta(minutes=45)).isoformat()
    inst["Tags"] = [{"Key": k, "Value": v} for k, v in tags.items()]

    with contextlib.redirect_stdout(io.StringIO()):
        second = cleanup(ec2, FakeGitHub(runners=[runner_record("i-other")]))["handler"]({}, None)
    assert still_running(ec2) == ["i-lease"], still_running(ec2)
    assert terminated_ids(ec2) == [], terminated_ids(ec2)
    assert second["held"] == ["i-lease"], second


def case_a_renewal_carries_the_seen_stamp_in_the_same_write():
    """A renewed lease and the seen stamp land together or not at all.

    Two separate CreateTags calls have two separate fates, and the one that
    matters for a working runner is the renewal. Carrying RunnerSeenAt on the
    renewal write means a runner whose lease was ever renewed is marked seen
    by construction, and a poll that renews leaves nothing to a second call.
    """
    result, ec2, _, _ = lease_poll(runners=[runner_record("i-lease")])
    assert result["renewed"] == ["i-lease"], result
    renewals = [{t["Key"] for t in kw["Tags"]} for kw in ec2.ops("create_tags")
                if any(t["Key"] == "LeaseExpires" for t in kw["Tags"])]
    assert renewals == [{"LeaseExpires", "RunnerSeenAt"}], renewals
    tags = {t["Key"] for t in ec2.instances[0]["Tags"]}
    assert {"LeaseExpires", "RunnerSeenAt"} <= tags, tags


def case_the_ceiling_terminate_precedes_any_tag_write_to_that_instance():
    """No CreateTags for an instance may run ahead of its ceiling decision.

    The seen stamp ran before age_policy(). CreateTags can stall for the rest
    of the Lambda's budget (boto3 retries a 60s read timeout), a timeout is
    not catchable, and the sweep is the only thing enforcing the lifetime
    bound, so a write that hangs ahead of the ceiling check defers the
    ceiling. The ceiling terminate has to be the first thing done to an
    instance that is over it.
    """
    result, ec2, _, _ = age_poll(HARD_CEILING_MINUTES + 5, runners=[runner_record()])
    assert result["hard_killed"] == ["i-aged"], result
    kill = ec2.journal.index("ec2:terminate:i-aged")
    writes = [i for i, e in enumerate(ec2.journal) if e.startswith("ec2:create_tags:i-aged:")]
    assert all(kill < w for w in writes), ec2.journal


def case_a_failed_seen_stamp_does_not_block_the_ceiling():
    """A rejected CreateTags must not escape into the sweep and skip the kill."""
    result, ec2, _, out = age_poll(HARD_CEILING_MINUTES + 5, runners=[runner_record()],
                                   create_tags_error=OSError("CreateTags rejected"))
    assert terminated_ids(ec2) == ["i-aged"], terminated_ids(ec2)
    assert result["hard_killed"] == ["i-aged"], result
    assert "HARD-CEILING KILL" in out, out


def case_a_truncated_runner_list_degrades_to_the_instance_count():
    """The webhook Lambda, same defect class: a short page is not four dead runners.

    get_online_runner_names() read one page and treated it as the whole roster,
    so online runners past the page boundary counted as absent, `counted` fell
    below the cap and the launcher added metal to a pool that was already full.
    Unknown health already has a defined answer here - degrade to the instance
    count - and a truncated read is unknown health.
    """
    ec2 = FakeEC2([instance(f"i-live{n}", "c5d.metal", "running", 60) for n in range(4)])
    roster = [{"id": n, "name": f"runner-i-live{n}", "status": "online", "busy": True}
              for n in range(4)]
    github = FakeGitHub(runners=roster[:1], runners_total=4)
    event = {"body": json.dumps({
        "action": "queued",
        "workflow_job": {"labels": ["self-hosted", "Linux", "X64"]},
    })}
    result = webhook(ec2, github=github)["handler"](event, None)
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "Max x86_64 runners (4) reached", result


def case_a_nameless_runner_record_cannot_stop_a_launch():
    """One malformed record must not take scale-up down with it.

    The set comprehension that read r['name'] sat outside the try in
    get_online_runner_names, so a record without a name raised KeyError out of
    get_capacity and out of the handler. GitHub delivers a workflow_job event
    once and never redelivers it, so the queued job waits for the next poll.
    The record now makes runner health unknown, which degrades the cap to the
    instance count: one instance of four, so the launch still goes ahead.
    """
    ec2 = FakeEC2([instance("i-live", "c5d.metal", "running", 60)])
    github = FakeGitHub(runners=[{"id": 1, "status": "online", "busy": False}])
    event = {"body": json.dumps({
        "action": "queued",
        "workflow_job": {"labels": ["self-hosted", "Linux", "X64"]},
    })}
    result = webhook(ec2, github=github)["handler"](event, None)
    assert len(launched_types(ec2)) == 1, launched_types(ec2)
    assert result["body"].startswith("Launched 1 x86_64 runner"), result

def webhook_capacity_poll(roster, live=4, runners_total=None, omit_runners_total=False,
                          runner_payloads=None):
    """One queued x86 event against `live` running instances and this roster."""
    ec2 = FakeEC2([instance(f"i-live{n}", "c5d.metal", "running", 60) for n in range(live)])
    event = {"body": json.dumps({
        "action": "queued",
        "workflow_job": {"labels": ["self-hosted", "Linux", "X64"]},
    })}
    github = FakeGitHub(runners=roster, runners_total=runners_total,
                        omit_runners_total=omit_runners_total,
                        runner_payloads=runner_payloads)
    result = webhook(ec2, github=github)["handler"](event, None)
    return result, ec2


def full_x86_roster(first):
    """Four online runners for the four instances webhook_capacity_poll() creates,
    with the first record replaced by `first`."""
    return [first] + [{"id": n, "name": f"runner-i-live{n}", "status": "online", "busy": True}
                      for n in range(1, 4)]


def case_a_nameless_runner_record_degrades_the_webhook_to_the_instance_count():
    """A record with no name is an online runner the cap cannot see.

    Skipping it kept the launcher up (the case above) and quietly took one
    runner out of `counted`: a full pool of four read as three online and the
    launcher added metal to it. Unknown health already has a defined answer
    here, the instance count, and a roster holding a record it cannot place
    is unknown health.
    """
    result, ec2 = webhook_capacity_poll(full_x86_roster({"id": 0, "status": "online", "busy": True}))
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "Max x86_64 runners (4) reached", result


def case_a_record_with_no_status_degrades_the_webhook_to_the_instance_count():
    """A record with no status is not offline; it is a field GitHub did not send.

    Read as offline it under-counts the pool by one, which is the expensive
    mistake this Lambda is documented to fail away from.
    """
    result, ec2 = webhook_capacity_poll(full_x86_roster({"id": 0, "name": "runner-i-live0", "busy": True}))
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "Max x86_64 runners (4) reached", result


def case_an_unreadable_total_count_degrades_the_webhook_to_the_instance_count():
    """The webhook's completeness check, disabled by a non-integer total_count."""
    roster = full_x86_roster({"id": 0, "name": "runner-i-live0", "status": "online", "busy": True})
    result, ec2 = webhook_capacity_poll(roster[:1], runners_total="4")
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "Max x86_64 runners (4) reached", result

def case_a_runner_list_without_total_count_degrades_the_webhook_to_the_instance_count():
    """No total_count is unknown health, for the same reason a non-integer one is."""
    roster = full_x86_roster({"id": 0, "name": "runner-i-live0", "status": "online", "busy": True})
    result, ec2 = webhook_capacity_poll(roster[:1], omit_runners_total=True)
    assert launched_types(ec2) == [], launched_types(ec2)
    assert result["body"] == "Max x86_64 runners (4) reached", result


def poll(github, env=None):
    """Run one cleanup poll and report what it asked the webhook to launch."""
    invoker = FakeLambdaClient()
    cleanup(FakeEC2(), github, invoker, env)["handler"]({}, None)
    return invoker.arch_invokes()


def case_real_work_behind_six_phantom_runs_is_found():
    """The six 2026-08-06 phantoms are newer than the real run and have no jobs.

    The runs endpoint returns newest first, so the phantoms fill the whole
    five-run sample and the real run is never reached. Driven through handler so
    the assertion is about runners launched, not about an internal helper.
    """
    phantoms = [run(31127540655 - i, "queued") for i in range(6)]
    real = run(31000000000, "queued")
    github = FakeGitHub(
        runs=phantoms + [real],
        jobs={real["id"]: [job("queued", "arm64"), job("queued", "arm64")],
              **{p["id"]: [] for p in phantoms}},
    )
    sample = github._payload("https://api.github.com/repos/x/actions/runs?status=queued&per_page=10")
    assert [r["id"] for r in sample["workflow_runs"]][:5] == [p["id"] for p in phantoms[:5]], \
        "the phantoms must occupy the whole old sample for this case to mean anything"
    assert poll(github) == {"arm64": 2}, poll(github)


def case_queued_jobs_in_an_in_progress_run_are_found():
    """Run 31202629167 held arm64 jobs queued for 45m while it was in_progress.

    status=queued never returns such a run, so its queued jobs were invisible.
    """
    live = run(31202629167, "in_progress")
    github = FakeGitHub(runs=[live], jobs={live["id"]: [
        job("in_progress", "arm64"), job("queued", "arm64"), job("queued", "x86_64"),
    ]})
    assert poll(github) == {"arm64": 1, "x86_64": 1}, poll(github)


def case_jobs_beyond_the_first_page_are_found():
    """A run with more jobs than one page must not hide the queued ones."""
    big = run(42, "queued")
    jobs = [job("completed", "arm64") for _ in range(100)] + [job("queued", "x86_64")]
    github = FakeGitHub(runs=[big], jobs={big["id"]: jobs})
    assert poll(github) == {"x86_64": 1}, poll(github)


def case_runs_beyond_the_first_page_are_found():
    """Real work sitting past the first page of runs must still be counted."""
    runs = [run(200000 - i, "queued") for i in range(101)]
    jobs = {r["id"]: [] for r in runs}
    jobs[runs[-1]["id"]] = [job("queued", "x86_64")]
    assert poll(FakeGitHub(runs=runs, jobs=jobs)) == {"x86_64": 1}


def case_queue_deeper_than_the_pool_launches_up_to_the_cap():
    """Seven queued arm64 jobs must fill the pool in one poll, not one per poll.

    And the whole deficit must travel in a SINGLE invocation per architecture:
    a burst of single-launch invocations, even serialized by reserved
    concurrency 1, can each miss the instance the previous one just launched
    (DescribeInstances is eventually consistent) and overshoot the cap.
    """
    busy = run(7, "queued")
    github = FakeGitHub(runs=[busy], jobs={busy["id"]: [job("queued", "arm64") for _ in range(7)]})
    invoker = FakeLambdaClient()
    cleanup(FakeEC2(), github, invoker)["handler"]({}, None)
    assert invoker.arch_invokes() == {"arm64": 4}, invoker.arch_invokes()
    assert invoker.invocations_per_arch() == {"arm64": 1}, invoker.invocations_per_arch()


def case_stale_describe_cannot_overshoot_the_cap():
    """The launch budget is bounded in-process, immune to describe lag.

    FakeEC2 never adds launched instances to its describe results -- the
    worst-case eventual-consistency window, forever. A launch_count of 7
    against an empty pool of max 4 must launch exactly 4, because the
    handler's own loop is the counter, not a re-read of EC2 state.
    """
    ec2 = FakeEC2([])
    event = {"body": json.dumps({
        "action": "queued",
        "workflow_job": {"labels": ["self-hosted", "Linux", "ARM64"]},
        "launch_count": 7,
    })}
    result = webhook(ec2)["handler"](event, None)
    assert "Launched 4 arm64 runner(s)" in result["body"], result
    assert len(launched_types(ec2)) == 4, launched_types(ec2)


def case_github_style_header_casing_verifies():
    """GitHub sends X-Hub-Signature-256; payload format 1.0 preserves that case.

    The lowercase-only lookup 401'd every real delivery regardless of secret --
    the actual root cause of the dead webhook path. The handler must verify
    with the header exactly as GitHub capitalizes it.
    """
    import hmac as hmac_mod
    import hashlib
    secret = "testsecret"
    body = json.dumps({
        "action": "queued",
        "workflow_job": {"labels": ["self-hosted", "Linux", "ARM64"]},
    })
    sig = "sha256=" + hmac_mod.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    event = {"body": body, "requestContext": {}, "headers": {"X-Hub-Signature-256": sig}}
    ec2 = FakeEC2([])
    result = webhook(ec2, github=FakeGitHub(), env={"WEBHOOK_SECRET": secret})["handler"](event, None)
    assert "Launched 1 arm64 runner(s)" in result["body"], result


def case_public_webhook_cannot_amplify_launch_count():
    """launch_count is honored only on IAM-authed direct invokes.

    A real GitHub delivery arrives through API Gateway (requestContext
    present). Even correctly signed, its launch_count must be ignored --
    otherwise anyone with the webhook secret could 4x every launch.
    """
    import hmac as hmac_mod
    import hashlib
    secret = "testsecret"
    body = json.dumps({
        "action": "queued",
        "workflow_job": {"labels": ["self-hosted", "Linux", "ARM64"]},
        "launch_count": 4,
        "queued_jobs": 4,
        "queued_on_demand": 4,
    })
    sig = "sha256=" + hmac_mod.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    event = {"body": body, "requestContext": {}, "headers": {"x-hub-signature-256": sig}}
    ec2 = FakeEC2([])
    result = webhook(ec2, env={"WEBHOOK_SECRET": secret})["handler"](event, None)
    assert "Launched 1 arm64 runner(s)" in result["body"], result
    assert len(launched_types(ec2)) == 1, launched_types(ec2)
    assert "InstanceMarketOptions" in ec2.ops("run_instances")[0]


def case_phantom_only_queue_launches_nothing():
    phantoms = [run(31127540655 - i, "queued") for i in range(6)]
    github = FakeGitHub(runs=phantoms, jobs={p["id"]: [] for p in phantoms})
    assert poll(github) == {}, poll(github)


def case_scan_stops_once_both_architectures_are_saturated():
    """Saturation is the only early exit, and it cannot change the outcome."""
    runs = [run(900 - i, "queued") for i in range(20)]
    jobs = {r["id"]: [job("queued", "arm64")] * 4 + [job("queued", "x86_64")] * 4 for r in runs}
    github = FakeGitHub(runs=runs, jobs=jobs)
    module = cleanup(FakeEC2(), github)
    demand = module["queued_demand"]("ghp_test", {"arm64": 4, "x86_64": 4})
    assert demand == {"arm64": 4, "x86_64": 4}, demand
    job_calls = [u for u in github.requests if "/jobs" in u]
    assert len(job_calls) == 1, f"scanned {len(job_calls)} runs after saturation"


def case_only_self_hosted_jobs_count():
    hosted = run(11, "queued")
    github = FakeGitHub(runs=[hosted], jobs={hosted["id"]: [
        {"name": "Lint", "status": "queued", "labels": ["ubuntu-latest"]},
    ]})
    demand = cleanup(FakeEC2(), github)["queued_demand"]("ghp_test", {"arm64": 4, "x86_64": 4})
    assert demand == {"arm64": 0, "x86_64": 0}, demand


# --------------------------------------------------------------------------
# Cases: each architecture has its own cap (local.runner_max_by_arch)
# --------------------------------------------------------------------------

SPLIT_CAPS = {"MAX_RUNNERS_ARM64": "8", "MAX_RUNNERS_X86_64": "4"}


def case_each_architecture_launches_up_to_its_own_cap():
    """A poll request for more than either pool holds fills each pool to its own cap."""
    for arch, cap in (("arm64", 8), ("x86_64", 4)):
        ec2 = FakeEC2([])
        labels = ["self-hosted", "Linux", "X64" if arch == "x86_64" else "ARM64"]
        event = {"body": json.dumps({"action": "queued", "workflow_job": {"labels": labels},
                                     "launch_count": 10})}
        result = webhook(ec2, env=SPLIT_CAPS)["handler"](event, None)
        assert f"Launched {cap} {arch} runner(s)" in result["body"], (arch, result)
        assert len(launched_types(ec2)) == cap, (arch, launched_types(ec2))


def case_a_full_x86_pool_does_not_stop_arm64_below_its_cap():
    """Five counted arm64 runners are under a cap of 8; four x86 runners fill a cap of 4."""
    for arch, counted, expected in (("arm64", 5, "Launched 1 arm64 runner(s)"),
                                    ("x86_64", 4, "Max x86_64 runners (4) reached")):
        module = webhook(FakeEC2([]), env=SPLIT_CAPS)
        module["get_capacity"] = lambda a, counted=counted: {
            "counted": counted, "instances": counted, "online": counted, "idle": 0,
            "booting": 0, "degraded": False, "available": []}
        result = module["handler"](queued_event(arch), None)
        assert expected in result["body"], (arch, result)


def case_the_poll_asks_each_architecture_for_up_to_its_own_cap():
    busy = run(7, "queued")
    github = FakeGitHub(runs=[busy], jobs={busy["id"]: [job("queued", "arm64") for _ in range(10)]
                                           + [job("queued", "x86_64") for _ in range(10)]})
    invoker = FakeLambdaClient()
    cleanup(FakeEC2(), github, invoker, env=SPLIT_CAPS)["handler"]({}, None)
    assert invoker.arch_invokes() == {"arm64": 8, "x86_64": 4}, invoker.arch_invokes()
    assert invoker.invocations_per_arch() == {"arm64": 1, "x86_64": 1}, invoker.invocations_per_arch()


def case_scan_keeps_counting_an_architecture_below_its_own_cap():
    """x86 saturates at 4 after one run; arm64 needs a second run to reach 8."""
    runs = [run(900 - i, "queued") for i in range(20)]
    jobs = {r["id"]: [job("queued", "arm64")] * 4 + [job("queued", "x86_64")] * 4 for r in runs}
    github = FakeGitHub(runs=runs, jobs=jobs)
    demand = cleanup(FakeEC2(), github)["queued_demand"]("ghp_test", {"arm64": 8, "x86_64": 4})
    assert demand == {"arm64": 8, "x86_64": 8}, demand
    job_calls = [u for u in github.requests if "/jobs" in u]
    assert len(job_calls) == 2, f"scanned {len(job_calls)} runs, expected 2"


def case_reuse_asks_for_a_claim_while_its_architecture_is_under_its_own_cap():
    """github-runner-reuse reads the same per-architecture cap as the webhook."""
    for counted, cap_env, asks in ((5, SPLIT_CAPS, True),
                                   (4, {"MAX_RUNNERS_ARM64": "4", "MAX_RUNNERS_X86_64": "8"}, False)):
        dynamodb, back = FakeDynamoDB([stream_row()]), FakeLambdaClient()
        module = reuse(FakeEC2([stream_host()]), dynamodb=dynamodb,
                       github=FakeGitHub(**queue_of(queued=2)), lambda_client=back, env=cap_env)
        module["get_capacity"] = lambda arch, counted=counted: {
            "counted": counted, "instances": counted, "online": counted, "idle": 0,
            "booting": 0, "degraded": False, "available": []}
        result = module["reuse_handler"](as_handoff(completed_event()), None)
        assert (result["statusCode"] == 202) is asks, (counted, cap_env, result)
        assert (len(back.calls) == 1) is asks, (counted, cap_env, back.calls)


def case_every_runner_lambda_gets_both_caps_from_one_map():
    """The webhook, reuse and cleanup functions read the caps from local.runner_max_by_arch."""
    tf = TF_FILE.read_text()
    for name in ("runner_webhook", "runner_reuse", "runner_cleanup"):
        start = tf.index(f'resource "aws_lambda_function" "{name}" {{')
        body = tf[start:tf.index("\n}\n", start)]
        for arch in ("arm64", "x86_64"):
            assert re.search(rf"MAX_RUNNERS_{arch.upper()}\s*=\s*tostring\(local\.runner_max_by_arch\.{arch}\)",
                             body), (name, arch)
        assert not re.search(r"\bMAX_RUNNERS\s*=", body), name


# --------------------------------------------------------------------------
# Cases: root volume initialization rate (local.runner_root_volume_initialization_rate)
# --------------------------------------------------------------------------

def terraform_initialization_rates():
    """The rates Terraform hands the webhook, as its environment renders them."""
    tf = TF_FILE.read_text()
    block = re.search(r"runner_root_volume_initialization_rate = \{\n(.*?)\n  \}", tf, re.S).group(1)
    rates = dict(re.findall(r"^\s*(arm64|x86_64)\s*=\s*(\d+)\s*$", block, re.M))
    assert set(rates) == {"arm64", "x86_64"}, block
    start = tf.index('resource "aws_lambda_function" "runner_webhook" {')
    body = tf[start:tf.index("\n}\n", start)]
    for arch in rates:
        assert re.search(rf"ROOT_VOLUME_INIT_RATE_{arch.upper()}\s*=\s*"
                         rf"tostring\(local\.runner_root_volume_initialization_rate\.{arch}\)", body), arch
    return {f"ROOT_VOLUME_INIT_RATE_{arch.upper()}": value for arch, value in rates.items()}


def root_volume(call):
    return call["BlockDeviceMappings"][0]["Ebs"]


def case_x86_root_volume_is_filled_at_the_terraform_rate_and_arm64s_is_not():
    """x64 runners ask EBS to fill the root volume at a rate in its 100 to 300 MiB/s range."""
    env = terraform_initialization_rates()
    rate = int(env["ROOT_VOLUME_INIT_RATE_X86_64"])
    assert 100 <= rate <= 300, rate
    assert env["ROOT_VOLUME_INIT_RATE_ARM64"] == "0", env
    ec2 = FakeEC2()
    webhook(ec2, env=env)["launch_runner"]("x86_64")
    assert root_volume(ec2.ops("run_instances")[0])["VolumeInitializationRate"] == rate, ec2.calls
    ec2 = FakeEC2()
    webhook(ec2, env=env)["launch_runner"]("arm64")
    assert "VolumeInitializationRate" not in root_volume(ec2.ops("run_instances")[0]), ec2.calls
    # A Lambda environment without the variable launches as before.
    ec2 = FakeEC2()
    webhook(ec2)["launch_runner"]("x86_64")
    assert "VolumeInitializationRate" not in root_volume(ec2.ops("run_instances")[0]), ec2.calls


class RateRefusingEC2(FakeEC2):
    """Refuses every launch that carries an initialization rate, as EBS does past its quota."""

    def run_instances(self, **kw):
        if "VolumeInitializationRate" in root_volume(kw):
            self.calls.append(("run_instances", json.loads(json.dumps(kw))))
            raise Exception("An error occurred (InvalidParameterValue) when calling the RunInstances "
                            "operation: The requested volume initialization rate cannot be delivered")
        return super().run_instances(**kw)


def case_a_refused_initialization_rate_launches_the_same_pool_without_it():
    """A rate EBS will not deliver costs the runner its fast volume, never its launch."""
    env = terraform_initialization_rates()
    ec2 = RateRefusingEC2()
    instance_id, instance_type = webhook(ec2, env=env)["launch_runner"]("x86_64")
    calls = ec2.ops("run_instances")
    assert len(calls) == 2, calls
    assert "VolumeInitializationRate" in root_volume(calls[0]), calls
    assert "VolumeInitializationRate" not in root_volume(calls[1]), calls
    assert launched_pools(ec2) == [(SUBNET_C, type_order()[0])] * 2, launched_pools(ec2)
    assert instance_type == type_order()[0], instance_type


def case_a_refused_initialization_rate_stays_off_for_the_rest_of_the_batch():
    """After one refusal, the other launches of the same poll do not ask again."""
    class UniqueRateRefusingEC2(RateRefusingEC2):
        def run_instances(self, **kw):
            response = super().run_instances(**kw)
            response["Instances"][0]["InstanceId"] = f"i-{len(self.calls):017x}"
            return response

    ec2 = UniqueRateRefusingEC2()
    result = webhook(ec2, env=terraform_initialization_rates())["handler"](poll_request(4, "x86_64"), None)
    assert result["statusCode"] == 200, result
    rates = [root_volume(call).get("VolumeInitializationRate") for call in ec2.ops("run_instances")]
    rate = int(terraform_initialization_rates()["ROOT_VOLUME_INIT_RATE_X86_64"])
    assert rates == [rate, None, None, None, None], rates


def case_a_capacity_refusal_keeps_the_initialization_rate_for_the_next_pool():
    """Only a refusal of the rate drops it; a spot capacity error moves on with it."""
    env = terraform_initialization_rates()
    head, second = type_order()[:2]
    ec2 = FakeEC2(run_instances_errors={head: "InsufficientInstanceCapacity: no spot capacity"})
    webhook(ec2, env=env)["launch_runner"]("x86_64")
    calls = ec2.ops("run_instances")
    assert launched_pools(ec2) == [(SUBNET_C, head), (SUBNET_C, second)], launched_pools(ec2)
    assert all("VolumeInitializationRate" in root_volume(c) for c in calls), calls


def case_a_job_that_asks_for_on_demand_capacity_gets_an_on_demand_host():
    """fcvm's ci.yml asks for the on-demand label on a rerun, after a spot reclaim
    killed the first attempt (fcvm #834). The webhook buys that launch on-demand and
    tags it so; every other job still gets spot capacity."""
    for labels, market in ((["self-hosted", "Linux", "ARM64", "on-demand"], "on-demand"),
                           (["self-hosted", "Linux", "ARM64"], "spot")):
        ec2 = FakeEC2([])
        body = json.dumps({"action": "queued", "workflow_job": {"labels": labels}})
        result = webhook(ec2)["handler"]({"body": body}, None)
        assert result["statusCode"] == 200, result
        calls = ec2.ops("run_instances")
        assert len(calls) == 1, (market, calls)
        call = calls[0]
        assert ("InstanceMarketOptions" in call) is (market == "spot"), (market, call)
        tags = {t["Key"]: t["Value"] for spec in call["TagSpecifications"] for t in spec["Tags"]
                if spec["ResourceType"] == "instance"}
        assert tags.get("Market") == market, (market, tags)


def case_the_poll_asks_for_on_demand_hosts_for_the_jobs_that_asked():
    """One request per arch shares the cap even when EC2 sees no new launches."""
    busy = run(7, "queued")
    rerun = {"name": "job", "status": "queued", "labels": ["self-hosted", "Linux", "ARM64", "on-demand"]}
    github = FakeGitHub(runs=[busy], jobs={busy["id"]: [rerun, rerun] + [job("queued", "arm64")] * 3})
    invoker = FakeLambdaClient()
    env = {"MAX_RUNNERS_ARM64": "4", "MAX_RUNNERS_X86_64": "4"}
    cleanup(FakeEC2(), github, invoker, env=env)["handler"]({}, None)
    (request,) = invoker.invokes
    assert (request["queued_jobs"], request["queued_on_demand"], request["launch_count"]) == (5, 2, 4), request
    ec2 = FakeEC2([])  # accepted launches stay invisible to subsequent describes
    webhook(ec2, env=env)["handler"]({"body": json.dumps(request)}, None)
    assert ["InstanceMarketOptions" in call for call in ec2.ops("run_instances")] == [False, False, True, True]


def case_an_on_demand_runner_cannot_absorb_two_different_market_jobs():
    booting = instance("i-on-demand", "c7gd.metal", "pending", 1, arch="arm64", tags={"Market": "on-demand"})
    ec2 = FakeEC2([booting])
    request = {"action": "queued", "workflow_job": {"labels": ["ARM64"]},
               "queued_jobs": 2, "queued_on_demand": 1, "launch_count": 2}
    webhook(ec2)["handler"]({"body": json.dumps(request)}, None)
    (ordinary,) = ec2.ops("run_instances")
    assert "InstanceMarketOptions" in ordinary, ordinary


def case_mixed_poll_isolates_definite_on_demand_capacity_refusals():
    request = {"action": "queued", "workflow_job": {"labels": ["ARM64"]},
               "queued_jobs": 2, "queued_on_demand": 1, "launch_count": 2}
    for error, spot_allowed in ((FakeClientError("VcpuLimitExceeded"), True),
                                (FakeClientError("InsufficientInstanceCapacity"), True),
                                (FakeClientError("UnauthorizedOperation"), False),
                                (TimeoutError("request may have been accepted"), False)):
        class MarketEC2(FakeEC2):
            def run_instances(self, **kw):
                if "InstanceMarketOptions" not in kw:
                    self.calls.append(("run_instances", kw))
                    raise error
                return super().run_instances(**kw)

        ec2 = MarketEC2()
        reply = webhook(ec2)["handler"]({"body": json.dumps(request)}, None)
        markets = ["InstanceMarketOptions" in call for call in ec2.ops("run_instances")]
        if spot_allowed:
            assert markets.count(True) == 1 and markets.count(False) > 1, (error, markets)
            assert reply["statusCode"] == 200 and "On-demand arm64 capacity unavailable" in reply["body"], reply
        else:
            assert markets == [False] and reply["statusCode"] == 503, (error, markets, reply)


def case_a_warm_spot_host_is_not_claimed_for_an_on_demand_queue():
    ec2 = FakeEC2([stream_host()])
    dynamodb, invoker = FakeDynamoDB([stream_row()]), FakeLambdaClient()
    queue = queue_of()
    queue["jobs"][5001][0]["labels"].append("on-demand")
    reused = reuse(ec2, dynamodb=dynamodb, github=FakeGitHub(**queue), lambda_client=invoker)
    reply = reused["reuse_handler"](as_handoff(completed_event()), None)
    assert reply["statusCode"] == 200 and invoker.invokes == [], reply


def case_a_warm_on_demand_host_claim_retains_the_market_label():
    host = stream_host()
    host["Tags"].append({"Key": "Market", "Value": "on-demand"})
    ec2, dynamodb, invoker = FakeEC2([host, stream_host(WARM_TOO)]), FakeDynamoDB([stream_row()]), FakeLambdaClient()
    queue = queue_of()
    queue["jobs"][5001][0]["labels"].append("on-demand")
    github, ssm = FakeGitHub(**queue), FakeSSM()
    reused = reuse(ec2, dynamodb=dynamodb, github=github, lambda_client=invoker)
    assert reused["reuse_handler"](as_handoff(completed_event()), None)["statusCode"] == 202
    (request,) = invoker.invokes
    assert "on-demand" in request["workflow_job"]["labels"], request
    webhook(ec2, ssm=ssm, dynamodb=dynamodb, github=github)["handler"]({"body": json.dumps(request)}, None)
    assert bootstrap_names(ssm) == [f"/github-runner/bootstrap/{WARM}"], ssm.puts


def case_only_on_demand_jobs_do_not_hold_incompatible_idle_spot_capacity():
    queue = job("queued", "arm64")
    queue["labels"].append("on-demand")
    result, ec2, journal = idle_poll([runner_record("i-idle", busy=False)],
                                    runs=[run(6001, "in_progress")], jobs={6001: [queue]})
    assert result["idle_terminated"] == ["i-idle"], result
    assert journal.index("github:DELETE:/actions/runners/77") < journal.index("ec2:terminate:i-idle"), journal
    assert not still_running(ec2)


def case_an_on_demand_host_registers_with_the_on_demand_label():
    """The label comes from the instance's own IMDS life cycle, on boot and for
    every later job of a warm host."""
    tf = TF_FILE.read_text()
    assert "meta-data/instance-life-cycle" in tf
    assert 'RUNNER_LABELS="$RUNNER_LABEL,on-demand"' in tf
    assert '--labels "self-hosted,Linux,$${RUNNER_LABELS:-$RUNNER_LABEL}"' in tf
    assert "RUNNER_LABELS=%s" in tf


CASES = [v for k, v in sorted(globals().items()) if k.startswith("case_")]


def main():
    global WEBHOOK_SRC, CLEANUP_SRC, FRONT_SRC
    sources = extract_lambda_sources()
    if len(sources) != 2:
        print(f"FAIL: expected 2 Lambda heredocs in {TF_FILE.name}, found {len(sources)}")
        return 1
    WEBHOOK_SRC, CLEANUP_SRC = sources
    fronts = extract_lambda_sources(FRONT_FILE)
    if len(fronts) != 1:
        print(f"FAIL: expected 1 Lambda heredoc in {FRONT_FILE.name}, found {len(fronts)}")
        return 1
    FRONT_SRC = fronts[0]

    failures = 0
    for case in CASES:
        # Each case's own output (the Lambdas' logs) is held and shown only when the case fails, as unittest's buffer does.
        held = io.StringIO()
        try:
            with contextlib.redirect_stdout(held), contextlib.redirect_stderr(held):
                case()
        except Exception as e:
            failures += 1
            print(held.getvalue(), end="")
            print(f"FAIL {case.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(CASES) - failures}/{len(CASES)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
