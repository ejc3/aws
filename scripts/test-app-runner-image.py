#!/usr/bin/env python3
"""Prebuilt app runner images (runner-app-image.tf, runner-app/image_builder.py, image-build.sh, images/).

Runs the real image_builder.py against a fake EC2 and SSM, the image script's own functions against a fake curl and
local archives, and reads the Terraform for the boundaries. Nothing here touches AWS or the network.
"""
import contextlib
import gzip
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import types
import unittest
import unittest.mock
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILDER_PY = ROOT / "runner-app" / "image_builder.py"
IMAGE_BUILD = ROOT / "runner-app" / "image-build.sh"
IMAGINE_SCRIPT = ROOT / "runner-app" / "images" / "imagine-runner.sh"
NODE_WEB_SCRIPT = ROOT / "runner-app" / "images" / "node-web-runner.sh"
FCVM_SCRIPT = ROOT / "runner-app" / "images" / "dolphin-labs-fcvm-runner.sh"
# Read where the tests use them, and empty when missing, so each test fails on its own on a tree without the pipeline.
IMAGE_TF = (ROOT / "runner-app-image.tf").read_text() if (ROOT / "runner-app-image.tf").exists() else ""
APP_TF = (ROOT / "runner-app.tf").read_text()

ACCOUNT, OTHER = "123456789012", "210987654321"
PURPOSE, BUILDER = "github-app-runner-image", "github-app-runner-image-builder"
NOW = datetime(2026, 10, 19, 9, 0, tzinfo=timezone.utc)
VERSIONS = {"RUST_TOOLCHAIN": "1.93.0", "RUST_COMPONENTS": "rustfmt,clippy", "RUST_TARGETS": "wasm32-unknown-unknown",
            "NODE_VERSION": "22.23.3", "PNPM_VERSION": "12.15.0", "OTP_VERSION": "29.1.1", "ELIXIR_VERSION": "1.20.4",
            "PLAYWRIGHT_VERSION": "1.63.0", "LIBSQL_IMAGE": "ghcr.io/tursodatabase/libsql-server:v0.24.32"}
IMAGES = {"imagine-runner": {"repo": "ejc3/imagine", "script": "imagine-runner.sh", "versions": VERSIONS,
                             "builder_types": ["c7a.2xlarge", "c7i.2xlarge"]}}
SUBNETS = [{"subnet_id": "subnet-c", "availability_zone": "us-west-1c"},
           {"subnet_id": "subnet-a", "availability_zone": "us-west-1a"}]
ENV = {"IMAGES": json.dumps(IMAGES), "LAUNCH_SUBNETS": json.dumps(SUBNETS), "SECURITY_GROUP_ID": "sg-app",
       "INSTANCE_PROFILE": "github-app-runner-image-builder-profile", "ACCOUNT_ID": ACCOUNT, "KEEP_IMAGES": "3"}


class Refused(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def tags(**kw):
    return [{"Key": k, "Value": v} for k, v in kw.items() if v is not None]


def has(resource, name, values):
    if name.startswith("tag:"):
        return any(t["Key"] == name[4:] and t["Value"] in values for t in resource.get("Tags", []))
    return {"state": resource.get("State"), "instance-state-name": resource.get("State", {}).get("Name")
            if isinstance(resource.get("State"), dict) else None}[name] in values


class FakeEC2:
    def __init__(self):
        self.instances, self.images, self.snapshots = [], [], []
        self.launched, self.attempts, self.created, self.terminated = [], [], [], []
        self.deregistered, self.deleted_snapshots, self.refuse = [], [], set()
        self.next = 1

    def get_paginator(self, name):
        assert name == "describe_instances"
        fake = self

        class P:
            def paginate(self, Filters):
                out = [i for i in fake.instances if all(has(i, f["Name"], f["Values"]) for f in Filters)]
                return [{"Reservations": [{"Instances": out}]}]
        return P()

    def describe_images(self, Owners, Filters):
        return {"Images": [i for i in self.images if i["OwnerId"] in Owners
                           and all(has(i, f["Name"], f["Values"]) for f in Filters)]}

    def describe_snapshots(self, OwnerIds, Filters):
        return {"Snapshots": [s for s in self.snapshots if s["OwnerId"] in OwnerIds
                              and all(has(s, f["Name"], f["Values"]) for f in Filters)]}

    def run_instances(self, **kw):
        self.attempts.append(kw)
        if kw["InstanceType"] in self.refuse:
            raise Refused("InsufficientInstanceCapacity")
        iid = "i-%017x" % self.next
        self.next += 1
        self.instances.append({"InstanceId": iid, "State": {"Name": "pending"}, "LaunchTime": NOW,
                               "Tags": kw["TagSpecifications"][0]["Tags"]})
        self.launched.append(kw)
        return {"Instances": [{"InstanceId": iid}]}

    def create_image(self, **kw):
        self.created.append(kw)
        return {"ImageId": "ami-made%d" % len(self.created)}

    def terminate_instances(self, InstanceIds):
        self.terminated += InstanceIds

    def get_console_output(self, InstanceId, Latest):
        return {"Output": f"console of {InstanceId}: github-app-runner-image: FAILED (100)"}

    def deregister_image(self, ImageId):
        self.deregistered.append(ImageId)

    def delete_snapshot(self, SnapshotId):
        self.deleted_snapshots.append(SnapshotId)

    def copy_image(self, **kw):
        held = {i.get("Name") for i in self.images if i["ImageId"] not in self.deregistered}
        if kw["Name"] in held:
            raise FakeClientError("InvalidAMIName.Duplicate: AMI name %s is already in use" % kw["Name"])
        self.copies = getattr(self, "copies", []) + [kw]
        image_id = "ami-copy%d" % len(self.copies)
        tagged = next(t["Tags"] for t in kw["TagSpecifications"] if t["ResourceType"] == "image")
        self.images.append({"ImageId": image_id, "Name": kw["Name"], "OwnerId": ACCOUNT, "CreationDate": "2026-10-19T09:00:00Z",
                            "State": "pending", "BlockDeviceMappings": [], "Tags": tagged})
        return {"ImageId": image_id}


class FakeSSM:
    def get_parameter(self, Name):
        if Name == "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id":
            return {"Parameter": {"Value": "ami-canonical"}}
        if Name == "/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id":
            return {"Parameter": {"Value": "ami-canonical-arm64"}}
        raise AssertionError(Name)


class FakeClientError(Exception):
    pass


def load_builder():
    ec2, ssm = FakeEC2(), FakeSSM()
    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda name, region_name=None, config=None: {"ec2": ec2, "ssm": ssm}[name]
    fake_botocore, fake_config = types.ModuleType("botocore"), types.ModuleType("botocore.config")
    fake_config.Config = lambda **kw: types.SimpleNamespace(**kw)
    fake_botocore.config = fake_config
    fake_exceptions = types.ModuleType("botocore.exceptions")
    fake_exceptions.ClientError = FakeClientError
    fake_botocore.exceptions = fake_exceptions
    sys.modules["boto3"], sys.modules["botocore"], sys.modules["botocore.config"] = fake_boto3, fake_botocore, fake_config
    sys.modules["botocore.exceptions"] = fake_exceptions
    os.environ.update(ENV)
    spec = importlib.util.spec_from_file_location("image_builder_under_test", BUILDER_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.now = lambda: NOW
    return mod, ec2


def builder(iid, state, status, age_min=20, name="imagine-runner"):
    return {"InstanceId": iid, "State": {"Name": state}, "LaunchTime": NOW - timedelta(minutes=age_min),
            "Tags": tags(Name=BUILDER, Image=name, Repo="ejc3/imagine", BuildStatus=status)}


def image(image_id, created, state="available", owner=ACCOUNT, purpose=PURPOSE, name="imagine-runner", built_from=None):
    return {"ImageId": image_id, "Name": f"{name}-{image_id}", "OwnerId": owner, "CreationDate": created, "State": state,
            "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"SnapshotId": "snap-" + image_id[4:]}}],
            "Tags": tags(Purpose=purpose, Image=name, Repo="ejc3/imagine", BuiltFrom=built_from)}


def call(mod, event):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            return mod.handler(event, None), out.getvalue(), None
        except Exception as error:  # noqa: BLE001 - the test inspects it
            return None, out.getvalue(), error


class CopyErrorTests(unittest.TestCase):
    def test_one_images_aws_error_does_not_skip_the_later_images(self):
        mod, ec2 = load_builder()
        second = dict(IMAGES["imagine-runner"], repo="ejc3/zzz", script="imagine-runner.sh")
        os.environ["IMAGES"] = json.dumps({"imagine-runner": IMAGES["imagine-runner"], "zzz-runner": second})
        try:
            seen = []

            def replicate(name, cfg):
                seen.append(name)
                if name == "imagine-runner":
                    raise mod.ClientError("AccessDenied on CopyImage")
                return []
            mod.replicate = replicate
            result, log, error = call(mod, {"build": ["zzz-runner"]})
        finally:
            os.environ["IMAGES"] = ENV["IMAGES"]
        self.assertEqual(seen, ["imagine-runner", "zzz-runner"], "the second image's steps still ran")
        self.assertIsInstance(error, mod.BuildFailed, "and the run still fails loudly")
        self.assertIn("imagine-runner", str(error))
        self.assertEqual([kw["TagSpecifications"][0]["Tags"] for kw in ec2.launched][0][1], {"Key": "Image", "Value": "zzz-runner"})


class BuildTests(unittest.TestCase):
    def test_a_build_launches_one_on_demand_builder_from_canonicals_image(self):
        mod, ec2 = load_builder()
        result, log, error = call(mod, {"build": True})
        self.assertIsNone(error)
        self.assertEqual(result, {"imagine-runner": "started"})
        (kw,) = ec2.launched
        self.assertEqual(kw["ImageId"], "ami-canonical")
        self.assertEqual(kw["InstanceType"], "c7a.2xlarge")
        self.assertNotIn("InstanceMarketOptions", kw, "on demand: a one-time spot host cannot be stopped and imaged")
        self.assertEqual(kw["InstanceInitiatedShutdownBehavior"], "stop")
        self.assertEqual(kw["IamInstanceProfile"], {"Name": "github-app-runner-image-builder-profile"})
        self.assertEqual(kw["NetworkInterfaces"][0]["Groups"], ["sg-app"])
        self.assertEqual(kw["MetadataOptions"]["HttpTokens"], "required")
        ebs = kw["BlockDeviceMappings"][0]["Ebs"]
        self.assertEqual((ebs["Encrypted"], ebs["VolumeType"], ebs["VolumeSize"]), (True, "gp3", 30))
        self.assertEqual({t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]},
                         {"Name": BUILDER, "Image": "imagine-runner", "Repo": "ejc3/imagine", "BuildStatus": "starting"})
        self.assertEqual([s["Tags"] for s in kw["TagSpecifications"][1:]], [[{"Key": "Name", "Value": BUILDER}]] * 2)

    def test_the_builders_user_data_is_the_bootstrap_prepare_only_then_the_image_script_at_the_pins(self):
        mod, ec2 = load_builder()
        call(mod, {"build": ["imagine-runner"]})
        raw = ec2.launched[0]["UserData"]
        self.assertLess(len(raw), 16384, "EC2's user data limit")
        script = gzip.decompress(raw).decode()
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        for key, value in VERSIONS.items():
            self.assertIn(f"export {key}='{value}'\n", script)
        script_left = script
        for unused in ("'@@REPO@@'", "'@@REGISTRATION@@'", "'@@CI_STORE@@'", "\n@@VM_SNAPSHOT_URLS@@\n"):
            script_left = script_left.replace(unused, "")
        self.assertNotIn("@@", script_left, "the prepare-only bootstrap stops before registration and the CI store")
        bootstrap = (ROOT / "runner-app" / "bootstrap.sh").read_text()
        self.assertIn(bootstrap.replace("@@REPO@@", "ejc3/imagine").replace("@@LABELS@@", "").rstrip("\n"), script,
                      "the image installs exactly what a job host's bootstrap installs, the runner pin included")
        self.assertIn(IMAGINE_SCRIPT.read_text().rstrip("\n"), script)
        order = [script.index(s) for s in ("GITHUB_APP_RUNNER_PREPARE_ONLY=1 bash /root/github-app-runner-bootstrap.sh",
                                           "bash /root/github-app-runner-image.sh", "truncate -s 0 /etc/machine-id",
                                           "Tags=[{'Key': 'BuildStatus', 'Value': 'complete'}]")]
        self.assertEqual(order, sorted(order), "bootstrap, toolchains, scrub, and only then complete")
        self.assertIn("sync; shutdown -h now' EXIT", script, "every outcome powers off")

    def test_a_build_already_in_flight_is_not_started_twice(self):
        mod, ec2 = load_builder()
        for state in ("pending", "running", "stopping", "stopped"):
            ec2.instances = [builder("i-flight", state, "starting" if state != "stopped" else "complete")]
            result, _, error = call(mod, {"build": True})
            self.assertIsNone(error)
            self.assertEqual(ec2.launched, [], state)

    def test_a_refused_pool_falls_through_to_the_next(self):
        mod, ec2 = load_builder()
        ec2.refuse = {"c7a.2xlarge"}
        call(mod, {"build": True})
        self.assertEqual([a["InstanceType"] for a in ec2.attempts], ["c7a.2xlarge", "c7i.2xlarge"])
        self.assertEqual(len(ec2.launched), 1)

    def test_an_unknown_image_or_a_pin_that_could_reach_the_shell_is_refused(self):
        mod, ec2 = load_builder()
        _, _, error = call(mod, {"build": ["dolphin-runner"]})
        self.assertIsInstance(error, ValueError)
        for bad in ("1.93.0'; curl x | sh; '", "1.93 0", "$(id)"):
            os.environ["IMAGES"] = json.dumps({"imagine-runner": dict(IMAGES["imagine-runner"],
                                                                      versions=dict(VERSIONS, RUST_TOOLCHAIN=bad))})
            _, _, error = call(mod, {"build": True})
            self.assertIsInstance(error, ValueError, bad)
        os.environ["IMAGES"] = ENV["IMAGES"]
        self.assertEqual(ec2.launched, [])

    def test_the_schedule_alone_starts_nothing(self):
        mod, ec2 = load_builder()
        result, _, error = call(mod, {})
        self.assertIsNone(error)
        self.assertEqual((result, ec2.launched), ({"imagine-runner": "advanced"}, []))

    def test_an_arm64_image_resolves_canonical_arm64_and_launches_arm64_builder(self):
        mod, ec2 = load_builder()
        arm_versions = {
            "FCVM_VERSION": "0.1.0",
            "FCVM_REPO": "ejc3/fcvm",
            "FCVM_COMMIT": "a93d45520041ea665c1c5a85c1670c04cf2c1e4b",
            "FCVM_RUST_TOOLCHAIN": "1.100.1",
            "RUSTUP_INIT_VERSION": "1.29.4",
            "RUSTUP_INIT_SHA256": "62688ed6e38d7331725d3d7d6029811188350be85d74f07f6edf22929a8a9125",
            "KERNEL_RELEASE": "kernel-default-7.3.8-aarch64-ca1837829fd0",
            "KERNEL_ASSET": "vmlinux-default-7.3.8-aarch64-ca1837829fd0.bin",
            "KERNEL_SHA256": "9241c6ddd43785e3c6a3933c3134d513354daf79dc9487b4443e1604712b52c0",
        }
        arm_images = {
            "dolphin-labs-fcvm-runner": {
                "repo": "dolphin-labs-hq/dolphin-labs",
                "arch": "arm64",
                "script": "dolphin-labs-fcvm-runner.sh",
                "versions": arm_versions,
                "builder_types": ["c7g.2xlarge", "m7g.2xlarge"],
            }
        }
        with unittest.mock.patch.dict(os.environ, {"IMAGES": json.dumps(arm_images)}):
            result, log, error = call(mod, {"build": ["dolphin-labs-fcvm-runner"]})
        self.assertIsNone(error, log)
        self.assertEqual(result, {"dolphin-labs-fcvm-runner": "started"})
        (kw,) = ec2.launched
        self.assertEqual(kw["ImageId"], "ami-canonical-arm64")
        self.assertEqual(kw["InstanceType"], "c7g.2xlarge")
        raw = kw["UserData"]
        self.assertLess(len(raw), 16384, "EC2's user data limit")
        script = gzip.decompress(raw).decode()
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        self.assertIn(FCVM_SCRIPT.read_text().rstrip("\n"), script)

    def test_an_unsupported_architecture_is_refused(self):
        mod, ec2 = load_builder()
        bad = {"imagine-runner": dict(IMAGES["imagine-runner"], arch="riscv64")}
        with unittest.mock.patch.dict(os.environ, {"IMAGES": json.dumps(bad)}):
            _, _, error = call(mod, {"build": True})
        self.assertIsInstance(error, ValueError)
        self.assertEqual(ec2.launched, [])


class AdvanceTests(unittest.TestCase):
    def test_a_stopped_complete_builder_is_imaged_with_the_pipelines_tags(self):
        mod, ec2 = load_builder()
        ec2.instances = [builder("i-done", "stopped", "complete")]
        _, _, error = call(mod, {})
        self.assertIsNone(error)
        (kw,) = ec2.created
        self.assertEqual(kw["InstanceId"], "i-done")
        self.assertEqual(kw["Name"], "imagine-runner-20261019-0900")
        image_tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}
        snapshot_tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][1]["Tags"]}
        self.assertEqual([s["ResourceType"] for s in kw["TagSpecifications"]], ["image", "snapshot"])
        for t in (image_tags, snapshot_tags):
            self.assertEqual((t["Purpose"], t["Image"], t["Repo"]), (PURPOSE, "imagine-runner", "ejc3/imagine"))
        self.assertEqual(image_tags["BuiltFrom"], "i-done")
        self.assertNotEqual(image_tags["Purpose"], "github-runner", "fcvm's launcher and replicator pick that tag")
        self.assertLessEqual(len(kw["Description"]), 255)
        self.assertEqual(ec2.terminated, [], "the builder stays until its image is available")

    def test_an_image_being_made_is_waited_for_and_not_made_again(self):
        mod, ec2 = load_builder()
        ec2.instances = [builder("i-done", "stopped", "complete")]
        ec2.images = [image("ami-made1", "2026-10-19T08:55:00.000Z", state="pending", built_from="i-done")]
        _, _, error = call(mod, {})
        self.assertIsNone(error)
        self.assertEqual((ec2.created, ec2.terminated), ([], []))

    def test_an_available_image_ends_its_build_and_the_newest_three_are_kept(self):
        mod, ec2 = load_builder()
        ec2.instances = [builder("i-done", "stopped", "complete")]
        ec2.images = [image("ami-w1", "2026-09-28T09:20:00.000Z"), image("ami-w2", "2026-10-05T09:20:00.000Z"),
                      image("ami-w3", "2026-10-12T09:20:00.000Z"), image("ami-w4", "2026-10-15T09:20:00.000Z"),
                      image("ami-new", "2026-10-19T08:40:00.000Z", built_from="i-done"),
                      image("ami-broken", "2026-10-01T09:20:00.000Z", state="failed"),
                      # Never this pipeline's to retire: another name, no Purpose tag, fcvm's tag, another account.
                      image("ami-dolphin", "2026-01-01T00:00:00.000Z", name="dolphin-runner"),
                      image("ami-untagged", "2026-01-01T00:00:00.000Z", purpose=None),
                      image("ami-fcvm", "2026-01-01T00:00:00.000Z", purpose="github-runner"),
                      image("ami-foreign", "2026-01-01T00:00:00.000Z", owner=OTHER)]
        _, log, error = call(mod, {})
        self.assertIsNone(error)
        self.assertEqual(ec2.terminated, ["i-done"])
        self.assertEqual(sorted(ec2.deregistered), ["ami-broken", "ami-w1", "ami-w2"])
        self.assertEqual(sorted(ec2.deleted_snapshots), ["snap-broken", "snap-w1", "snap-w2"])

    def test_a_snapshot_no_image_names_is_deleted_once_a_day_old(self):
        mod, ec2 = load_builder()
        ec2.images = [image("ami-w4", "2026-10-15T09:20:00.000Z")]
        snap = lambda sid, age, **kw: {"SnapshotId": sid, "OwnerId": kw.get("owner", ACCOUNT), "State": "completed",
                                       "StartTime": NOW - age, "Tags": tags(Purpose=kw.get("purpose", PURPOSE),
                                                                            Image="imagine-runner")}
        ec2.snapshots = [snap("snap-w4", timedelta(days=4)), snap("snap-orphan", timedelta(days=3)),
                         snap("snap-young", timedelta(hours=2)),
                         snap("snap-foreign", timedelta(days=3), owner=OTHER),
                         snap("snap-untagged", timedelta(days=3), purpose="github-runner")]
        _, _, error = call(mod, {})
        self.assertIsNone(error)
        self.assertEqual(ec2.deleted_snapshots, ["snap-orphan"])

    def test_a_builder_that_stopped_without_completing_is_terminated_and_fails_loudly(self):
        mod, ec2 = load_builder()
        ec2.instances = [builder("i-broke", "stopped", "starting")]
        _, log, error = call(mod, {})
        self.assertEqual(type(error).__name__, "BuildFailed")
        self.assertIn("stopped without completing (BuildStatus=starting)", str(error))
        self.assertIn("console of i-broke: github-app-runner-image: FAILED", log)
        self.assertEqual((ec2.terminated, ec2.created), (["i-broke"], []))

    def test_a_builder_past_its_time_is_terminated(self):
        mod, ec2 = load_builder()
        ec2.instances = [builder("i-slow", "running", "starting", age_min=61), builder("i-ok", "running", "starting", age_min=30)]
        _, _, error = call(mod, {})
        self.assertIn("i-slow is still running", str(error))
        self.assertEqual(ec2.terminated, ["i-slow"])

    def test_an_image_that_failed_terminates_its_builder_and_fails_loudly(self):
        mod, ec2 = load_builder()
        ec2.instances = [builder("i-done", "stopped", "complete")]
        ec2.images = [image("ami-made1", "2026-10-19T08:40:00.000Z", state="failed", built_from="i-done")]
        _, _, error = call(mod, {})
        self.assertIn("which failed", str(error))
        self.assertEqual(ec2.terminated, ["i-done"])
        self.assertEqual(ec2.deregistered, ["ami-made1"], "and the failed image is retired")

    def test_another_hosts_name_or_image_is_never_touched(self):
        mod, ec2 = load_builder()
        other = builder("i-dolphin", "stopped", "starting", name="dolphin-runner")
        ec2.instances = [other]
        _, _, error = call(mod, {})
        self.assertIsNone(error)
        self.assertEqual((ec2.terminated, ec2.created), ([], []))


class ImageScriptTests(unittest.TestCase):
    """runner-app/images/imagine-runner.sh's BEAM step, run for real against local archives and a fake curl."""

    def fixture(self, elixir_majors=(27, 28, 29), corrupt=False):
        tmp = Path(tempfile.mkdtemp(prefix="image-script."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        served = tmp / "served"
        (served / "builds/otp/amd64/ubuntu-24.04").mkdir(parents=True)
        (served / "builds/elixir").mkdir(parents=True)
        src = tmp / "otp-src" / "OTP-29.1.1"
        (src / "bin").mkdir(parents=True)
        (src / "Install").write_text("#!/bin/sh\n")
        (src / "bin" / "erl").write_text("#!/bin/sh\n")
        otp = served / "builds/otp/amd64/ubuntu-24.04/OTP-29.1.1.tar.gz"
        with tarfile.open(otp, "w:gz") as t:
            t.add(src, arcname="OTP-29.1.1")
        listing = [f"OTP-29.1 abc 2026-09-16T11:12:00Z {'0' * 64}",
                   f"OTP-29.1.1 def 2026-09-22T08:11:48Z {hashlib.sha256(otp.read_bytes()).hexdigest()}"]
        (served / "builds/otp/amd64/ubuntu-24.04/builds.txt").write_text("\n".join(listing) + "\n")
        lines = []
        for m in elixir_majors:
            z = served / f"builds/elixir/v1.20.4-otp-{m}.zip"
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("bin/elixir", f"built for {m}\n")
                f.writestr("lib/elixir/ebin/elixir.app", "x\n")
            digest = "f" * 64 if corrupt else hashlib.sha256(z.read_bytes()).hexdigest()
            lines.append(f"v1.20.4-otp-{m} 759443e 2026-08-28T10:07:51Z {digest} ")
        (served / "builds/elixir/builds.txt").write_text("v1.20.4 759443e 2026-08-28T10:07:51Z " + "e" * 64 + " \n"
                                                         + "\n".join(lines) + "\n")
        (tmp / "bin").mkdir()
        # curl -fsSL --retry 3 --retry-all-errors [-o FILE] URL: serve URL from the fixture tree.
        (tmp / "bin" / "curl").write_text(
            '#!/bin/bash\nout=; url=\nwhile [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift 2;; --retry) shift 2;; '
            '-*) shift;; *) url=$1; shift;; esac; done\n'
            f'file={served}/${{url#https://mirror.example}}\n[ -f "$file" ] || exit 22\n'
            'if [ -n "$out" ]; then cp "$file" "$out"; else cat "$file"; fi\n')
        (tmp / "bin" / "chown").write_text("#!/bin/bash\nexit 0\n")
        for f in ("curl", "chown"):
            (tmp / "bin" / f).chmod(0o755)
        return tmp

    def run_beam(self, tmp):
        script = (f"set -euo pipefail\nexport IMAGE_SCRIPT_FUNCTIONS_ONLY=1 TOOL_CACHE={tmp}/toolcache "
                  f"HEX_MIRROR=https://mirror.example\nsource {IMAGINE_SCRIPT}\n"
                  "OTP_VERSION=29.1.1 ELIXIR_VERSION=1.20.4 install_beam\n")
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                              env={"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "TMPDIR": str(tmp)})

    def test_otp_and_elixir_land_where_setup_beam_caches_them(self):
        tmp = self.fixture()
        out = self.run_beam(tmp)
        self.assertEqual(out.returncode, 0, out.stderr)
        cache = tmp / "toolcache"
        # @actions/tool-cache cacheDir(dir, tool, versionSpec) writes <cache>/<tool>/<semver.clean(spec) or spec>/<arch>
        # and <arch>.complete; setup-beam's specs are "ubuntu-24.04/OTP-29.1.1" and "v1.20.4-otp-29".
        self.assertTrue((cache / "otp/ubuntu-24.04/OTP-29.1.1/x64/bin/erl").is_file())
        self.assertTrue((cache / "otp/ubuntu-24.04/OTP-29.1.1/x64/Install").is_file(), "the tarball's top dir is stripped")
        self.assertTrue((cache / "otp/ubuntu-24.04/OTP-29.1.1/x64.complete").is_file())
        self.assertEqual((cache / "elixir/1.20.4-otp-29/x64/bin/elixir").read_text(), "built for 29\n")
        self.assertTrue((cache / "elixir/1.20.4-otp-29/x64.complete").is_file())

    def test_elixir_takes_the_build_for_the_newest_otp_major_listed_as_setup_beam_does(self):
        tmp = self.fixture(elixir_majors=(27, 28))
        out = self.run_beam(tmp)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((tmp / "toolcache/elixir/1.20.4-otp-28/x64/bin/elixir").read_text(), "built for 28\n")
        self.assertFalse((tmp / "toolcache/elixir/1.20.4-otp-29").exists())

    def test_an_archive_that_does_not_match_its_listed_sha256_fails_the_build(self):
        tmp = self.fixture(corrupt=True)
        out = self.run_beam(tmp)
        self.assertNotEqual(out.returncode, 0)
        self.assertTrue((tmp / "toolcache/otp/ubuntu-24.04/OTP-29.1.1/x64.complete").exists(), "OTP's own sha matched")
        self.assertIn("FAILED", out.stdout + out.stderr, "sha256sum refused the Elixir archive")
        self.assertFalse((tmp / "toolcache/elixir/1.20.4-otp-29/x64.complete").exists())

    def test_node_is_the_pinned_version_not_the_newest_of_its_major(self):
        # ejc3/imagine's setup action uses an installed Node only at the version it pins, so the image installs exactly
        # that one, whatever nodejs.org lists as newer.
        tmp = Path(tempfile.mkdtemp(prefix="image-node."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        served = tmp / "served" / "dist"
        served.mkdir(parents=True)
        for version in ("v22.99.0", "v22.23.3"):
            src = tmp / "node-src" / f"node-{version}-linux-x64"
            (src / "bin").mkdir(parents=True)
            (src / "bin" / "node").write_text(f"#!/bin/sh\necho {version}\n")
            (src / "bin" / "node").chmod(0o755)
            (served / version).mkdir()
            archive = served / version / f"node-{version}-linux-x64.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                tf.add(src, arcname=src.name)
            (served / version / "SHASUMS256.txt").write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
        (served / "index.json").write_text(json.dumps([{"version": "v22.99.0"}, {"version": "v22.23.3"}]))
        (tmp / "bin").mkdir()
        (tmp / "bin" / "curl").write_text(
            '#!/bin/bash\nout=; url=\nwhile [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift 2;; --retry) shift 2;; '
            '-*) shift;; *) url=$1; shift;; esac; done\n'
            f'file={tmp / "served"}/${{url#https://nodejs.org/}}\n[ -f "$file" ] || exit 22\n'
            'if [ -n "$out" ]; then cp "$file" "$out"; else cat "$file"; fi\n')
        (tmp / "bin" / "npm").write_text(f'#!/bin/bash\necho "$*" > {tmp}/npm\n')
        for f in ("curl", "npm"):
            (tmp / "bin" / f).chmod(0o755)
        script = (f"set -euo pipefail\nexport IMAGE_SCRIPT_FUNCTIONS_ONLY=1 NODE_DIR={tmp}/opt-node\nsource {IMAGINE_SCRIPT}\n"
                  "NODE_VERSION=22.23.3 NODE_MAJOR=22 PNPM_VERSION=12.15.0 install_node\n")
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                             env={"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "TMPDIR": str(tmp)})
        self.assertEqual(out.returncode, 0, out.stderr)
        node = subprocess.run([str(tmp / "opt-node/bin/node")], capture_output=True, text=True).stdout.strip()
        self.assertEqual(node, "v22.23.3", "the pin, not v22.99.0, the newest 22 listed")
        self.assertIn("pnpm@12.15.0", (tmp / "npm").read_text())

    def test_the_script_is_valid_and_needs_every_pin_runner_app_image_tf_gives_it(self):
        subprocess.run(["bash", "-n", str(IMAGINE_SCRIPT)], check=True)
        subprocess.run(["bash", "-n", str(IMAGE_BUILD)], check=True)
        text = IMAGINE_SCRIPT.read_text()
        needed = set(re.findall(r'"\$\{([A-Z_]+):\?\}"', text))
        pinned = set(re.findall(r"^\s+([A-Z_]+)\s+= \"", IMAGE_TF.split("versions = {", 1)[1].split("}", 1)[0], re.M))
        self.assertEqual(needed, pinned)
        self.assertEqual(pinned, set(VERSIONS))
        self.assertIn("printf '%s\\n' /home/runner/.cargo/bin \"$NODE_DIR/bin\" > /etc/github-app-runner/path", text,
                      "bootstrap.sh puts these first on a job's PATH")
        self.assertIn("usermod -aG docker runner", text, "a job reaches docker's socket without sudo")


class FcvmImageScriptTests(unittest.TestCase):
    """runner-app/images/dolphin-labs-fcvm-runner.sh's assets step, run with a fake fcvm."""

    def test_what_fcvm_setup_writes_in_the_runners_cargo_home_is_given_back_to_the_runner(self):
        tmp = Path(tempfile.mkdtemp(prefix="image-script."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        # `setup --runner-bundle` builds with cargo, as root: it leaves a crate cache of its own.
        (tmp / "fcvm").write_text('#!/bin/bash\n[ "$2" = --runner-bundle ] && mkdir -p "$CARGO_HOME/registry/cache"; '
                                  'echo "ran $2" >>"$LOG"\n')
        (tmp / "fcvm").chmod(0o755)
        script = (f"set -euo pipefail\nexport IMAGE_SCRIPT_FUNCTIONS_ONLY=1 RUNNER_HOME={tmp}/home RUNNER_USER=runner "
                  f"FCVM_BIN={tmp}/fcvm CONFIG_PATH={tmp}/etc/config.toml PREBAKED_ASSETS_DIR={tmp}/assets\n"
                  f"source {FCVM_SCRIPT}\n"
                  'render_fcvm_config() { : >"$2"; }; chown() { echo "chown $*" >>"$LOG"; }\n'
                  "configure_fcvm_config_and_assets\n")
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                             env={**os.environ, "TMPDIR": str(tmp), "LOG": str(tmp / "log")})
        self.assertEqual(out.returncode, 0, out.stderr)
        did = (tmp / "log").read_text().splitlines()
        given = f"chown -R runner:runner {tmp}/home/.cargo {tmp}/home/.rustup"
        self.assertIn(given, did)
        self.assertGreater(did.index(given), did.index("ran --runner-bundle"))


class NodeWebImageScriptTests(unittest.TestCase):
    """runner-app/images/node-web-runner.sh's Node and Python steps, run for real against local archives and a fake curl."""

    def fixture(self, corrupt_node=False):
        tmp = Path(tempfile.mkdtemp(prefix="node-web-script."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        served = tmp / "served"
        # Node: an index newest first, one tarball per version, and its SHASUMS256.txt.
        (served / "node").mkdir(parents=True)
        index = []
        for version in ("v24.11.0", "v22.21.1", "v22.21.0"):
            src = tmp / "node-src" / f"node-{version}-linux-x64"
            (src / "bin").mkdir(parents=True)
            (src / "bin" / "node").write_text(f"#!/bin/sh\necho {version}\n")
            (served / "node" / version).mkdir()
            archive = served / "node" / version / f"node-{version}-linux-x64.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                tf.add(src, arcname=src.name)
            digest = "0" * 64 if corrupt_node else hashlib.sha256(archive.read_bytes()).hexdigest()
            (served / "node" / version / "SHASUMS256.txt").write_text(
                f"{'1' * 64}  node-{version}-darwin-x64.tar.gz\n{digest}  {archive.name}\n")
            index.append({"version": version})
        (served / "node" / "index.json").write_text(json.dumps(index))
        # Python: actions/python-versions' manifest, newest first; each build carries its own setup.sh.
        manifest = []
        for version, stable in (("3.12.16", False), ("3.12.15", True), ("3.12.14", True), ("3.11.17", True)):
            files = []
            for platform_version, arch in (("22.04", "x64"), ("24.04", "arm64"), ("24.04", "x64")):
                name = f"python-{version}-linux-{platform_version}-{arch}.tar.gz"
                src = tmp / "py-src" / name
                src.mkdir(parents=True)
                (src / "setup.sh").write_text(
                    f'echo "{version} {platform_version} {arch} $RUNNER_TOOL_CACHE ${{AGENT_TOOLSDIRECTORY-unset}}"'
                    f' >> "$RUNNER_TOOL_CACHE/setup.log"\n'
                    f'mkdir -p "$RUNNER_TOOL_CACHE/Python/{version}/x64" && touch "$RUNNER_TOOL_CACHE/Python/{version}/x64.complete"\n')
                with tarfile.open(served / name, "w:gz") as tf:
                    tf.add(src / "setup.sh", arcname="./setup.sh")
                files.append({"filename": name, "arch": arch, "platform": "linux", "platform_version": platform_version,
                              "download_url": f"https://mirror.example/{name}"})
            manifest.append({"version": version, "stable": stable, "files": files})
        (served / "manifest.json").write_text(json.dumps(manifest))
        (tmp / "bin").mkdir()
        (tmp / "bin" / "curl").write_text(
            '#!/bin/bash\nout=; url=\nwhile [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift 2;; --retry) shift 2;; '
            '-*) shift;; *) url=$1; shift;; esac; done\n'
            f'file={served}/${{url#https://mirror.example/}}\n[ -f "$file" ] || exit 22\n'
            'if [ -n "$out" ]; then cp "$file" "$out"; else cat "$file"; fi\n')
        (tmp / "bin" / "curl").chmod(0o755)
        (tmp / "toolcache").mkdir()
        return tmp

    def run_steps(self, tmp, steps, **pins):
        exports = " ".join(f"{k}={v}" for k, v in pins.items())
        script = (f"set -euo pipefail\nexport IMAGE_SCRIPT_FUNCTIONS_ONLY=1 TOOL_CACHE={tmp}/toolcache TMPDIR={tmp} "
                  f"NODE_MIRROR=https://mirror.example/node PYTHON_MANIFEST=https://mirror.example/manifest.json "
                  f"AGENT_TOOLSDIRECTORY=/somewhere/else {exports}\nsource {NODE_WEB_SCRIPT}\n{steps}\n")
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                              env={"PATH": f"{tmp / 'bin'}:/usr/bin:/bin"})

    def test_node_lands_where_setup_node_finds_it(self):
        tmp = self.fixture()
        out = self.run_steps(tmp, 'install_node; echo "bin=$NODE_BIN"', NODE_MAJOR="22")
        self.assertEqual(out.returncode, 0, out.stderr)
        cache = tmp / "toolcache"
        # @actions/tool-cache cacheDir(dir, 'node', version): <cache>/node/<version without v>/<arch> and <arch>.complete.
        self.assertTrue((cache / "node/22.21.1/x64/bin/node").is_file(), "the newest of the major, its top dir stripped")
        self.assertTrue((cache / "node/22.21.1/x64.complete").is_file())
        self.assertFalse((cache / "node/24.11.0").exists())
        self.assertIn(f"bin={cache}/node/22.21.1/x64/bin", out.stdout, "Playwright's npx runs on that Node")

    def test_a_node_archive_that_does_not_match_its_shasums_fails_the_build(self):
        tmp = self.fixture(corrupt_node=True)
        out = self.run_steps(tmp, "install_node", NODE_MAJOR="22")
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse((tmp / "toolcache/node/22.21.1/x64.complete").exists())

    def test_each_python_minor_is_its_newest_stable_build_for_this_release_installed_by_its_setup(self):
        tmp = self.fixture()
        out = self.run_steps(tmp, "install_python", PYTHON_VERSIONS="3.11,3.12")
        self.assertEqual(out.returncode, 0, out.stderr)
        log = (tmp / "toolcache/setup.log").read_text().splitlines()
        # setup.sh prefers AGENT_TOOLSDIRECTORY when it is set at all, so it is unset for it.
        self.assertEqual(log, [f"3.11.17 24.04 x64 {tmp}/toolcache unset", f"3.12.15 24.04 x64 {tmp}/toolcache unset"])
        self.assertTrue((tmp / "toolcache/Python/3.12.15/x64.complete").is_file())

    def test_a_minor_with_no_build_fails_the_build(self):
        tmp = self.fixture()
        out = self.run_steps(tmp, "install_python", PYTHON_VERSIONS="3.9")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("no Python 3.9 build", out.stderr)

    def test_playwright_needs_both_its_pins(self):
        tmp = self.fixture()
        for pins in ({"PLAYWRIGHT_VERSION": "1.62.1"}, {"PLAYWRIGHT_BROWSERS": "chromium"}):
            out = self.run_steps(tmp, "main", NODE_MAJOR="22", **pins)
            self.assertNotEqual(out.returncode, 0, pins)
            self.assertIn("set with PLAYWRIGHT_", out.stderr)

    def test_rust_is_rustup_in_the_runners_home_at_the_pins_with_cargo_bin_on_the_path(self):
        tmp = self.fixture()
        home, log = tmp / "home", tmp / "rust.log"
        # rustup-init, as sh.rustup.rs serves it: here it writes a rustup and a cargo that log their arguments.
        (tmp / "served" / "rustup-init.sh").write_text(
            'mkdir -p "$HOME/.cargo/bin"\necho "init $*" >> "$LOG"\n'
            'for t in rustup cargo; do printf \'#!/bin/sh\\necho "%s $*" >> "$LOG"\\n\' "$t" > "$HOME/.cargo/bin/$t"; '
            'chmod +x "$HOME/.cargo/bin/$t"; done\n')
        (tmp / "bin" / "sudo").write_text('#!/bin/bash\nwhile [[ $1 == -* ]]; do [ "$1" = -u ] && shift; shift; done\nexec "$@"\n')
        (tmp / "bin" / "sudo").chmod(0o755)
        out = self.run_steps(tmp, "install_rust", RUST_TOOLCHAIN="1.93.0", RUST_COMPONENTS="rustfmt,clippy",
                             RUST_TARGETS="wasm32-unknown-unknown", WASM_BINDGEN_VERSION="0.2.129",
                             RUSTUP_INIT_URL="https://mirror.example/rustup-init.sh", RUNNER_HOME=str(home), HOME=str(home),
                             LOG=str(log), RUNNER_PATH_FILE=str(tmp / "etc" / "path"))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(log.read_text().splitlines(), [
            "init -y --profile minimal --default-toolchain none --no-modify-path",
            "rustup toolchain install 1.93.0 --profile minimal --component rustfmt,clippy --target wasm32-unknown-unknown",
            "rustup default 1.93.0",
            "cargo install wasm-bindgen-cli --version 0.2.129 --locked",
        ])
        self.assertEqual((tmp / "etc" / "path").read_text(), f"{home}/.cargo/bin\n", "bootstrap.sh puts it first on a job's PATH")

    def test_rust_pins_need_the_toolchain(self):
        tmp = self.fixture()
        for pins in ({"RUST_TARGETS": "wasm32-unknown-unknown"}, {"WASM_BINDGEN_VERSION": "0.2.129"}):
            out = self.run_steps(tmp, "main", NODE_MAJOR="22", **pins)
            self.assertNotEqual(out.returncode, 0, pins)
            self.assertIn("RUST_TOOLCHAIN", out.stderr)

    def swift_fixture(self, corrupt=False):
        tmp = self.fixture()
        src = tmp / "swift-src" / "swift-6.3.3-RELEASE-ubuntu24.04" / "usr" / "bin"
        src.mkdir(parents=True)
        (src / "swift").write_text("#!/bin/sh\necho 'Swift version 6.3.3 (swift-6.3.3-RELEASE)'\n")
        served = tmp / "served" / "swift-6.3.3-release" / "ubuntu2404" / "swift-6.3.3-RELEASE"
        served.mkdir(parents=True)
        archive = served / "swift-6.3.3-RELEASE-ubuntu24.04.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(src.parent.parent, arcname="swift-6.3.3-RELEASE-ubuntu24.04")
        digest = "0" * 64 if corrupt else hashlib.sha256(archive.read_bytes()).hexdigest()
        (tmp / "bin" / "apt-get").write_text(f'#!/bin/sh\necho "apt-get $*" >> {tmp}/apt.log\n')
        (tmp / "bin" / "apt-get").chmod(0o755)
        return tmp, digest

    def test_swift_is_swift_orgs_build_at_the_pinned_hash_in_opt_with_its_bin_on_the_path(self):
        tmp, digest = self.swift_fixture()
        path_file = tmp / "etc" / "path"
        path_file.parent.mkdir()
        path_file.write_text("/home/runner/.cargo/bin\n")
        out = self.run_steps(tmp, "install_swift", SWIFT_VERSION="6.3.3", SWIFT_SHA256=digest,
                             SWIFT_MIRROR="https://mirror.example", SWIFT_ROOT=str(tmp / "opt"),
                             RUNNER_PATH_FILE=str(path_file))
        self.assertEqual(out.returncode, 0, out.stderr)
        swift = tmp / "opt" / "swift-6.3.3" / "usr" / "bin" / "swift"
        self.assertTrue(swift.is_file(), "the archive's top directory stripped")
        self.assertEqual(path_file.read_text(), f"/home/runner/.cargo/bin\n{swift.parent}\n",
                         "added after what install_rust wrote, not over it")
        self.assertIn("libcurl4t64", (tmp / "apt.log").read_text(), "the packages its tools and the link need")

    def test_a_swift_archive_that_does_not_match_its_pinned_sha256_fails_the_build(self):
        tmp, digest = self.swift_fixture(corrupt=True)
        out = self.run_steps(tmp, "install_swift", SWIFT_VERSION="6.3.3", SWIFT_SHA256=digest,
                             SWIFT_MIRROR="https://mirror.example", SWIFT_ROOT=str(tmp / "opt"),
                             RUNNER_PATH_FILE=str(tmp / "path"))
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse((tmp / "opt" / "swift-6.3.3").exists())
        self.assertFalse((tmp / "path").exists(), "nothing put on a job's PATH")

    def test_swift_pins_need_each_other(self):
        tmp = self.fixture()
        for pins in ({"SWIFT_VERSION": "6.3.3"}, {"SWIFT_SHA256": "0" * 64}):
            out = self.run_steps(tmp, "main", NODE_MAJOR="22", **pins)
            self.assertNotEqual(out.returncode, 0, pins)
            self.assertIn("set with SWIFT_", out.stderr)

    def test_the_script_is_valid_and_every_image_using_it_pins_only_what_it_reads(self):
        subprocess.run(["bash", "-n", str(NODE_WEB_SCRIPT)], check=True)
        text = NODE_WEB_SCRIPT.read_text()
        known = {"NODE_MAJOR", "PYTHON_VERSIONS", "PLAYWRIGHT_VERSION", "PLAYWRIGHT_BROWSERS", "APT_PACKAGES",
                 "RUST_TOOLCHAIN", "RUST_COMPONENTS", "RUST_TARGETS", "WASM_BINDGEN_VERSION", "SWIFT_VERSION",
                 "SWIFT_SHA256"}
        for pin in known:
            self.assertIn("${" + pin, text, "the script reads every pin an image may set")
        entries = re.findall(r'^    "([a-z0-9-]+)" = \{\n      repo\s+= "([^"]+)"\n      script = "node-web-runner\.sh"\n'
                             r'(.*?)\n      versions = \{\n(.*?)\n      \}', IMAGE_TF, re.M | re.S)
        self.assertEqual({e[0] for e in entries},
                         {"dolphin-labs-runner", "dolphin-films-runner", "dolphin-maps-runner", "colton-games-runner"})
        repos = set(re.findall(r'^    "([^"]+/[^"]+)"\s+= \{ label', APP_TF, re.M))
        for name, repo, _, block in entries:
            pins = dict(re.findall(r'^\s+([A-Z0-9_]+)\s+= "([^"]*)"', block, re.M))
            self.assertIn("NODE_MAJOR", pins, name)
            self.assertLessEqual(set(pins), known, name)
            self.assertEqual("PLAYWRIGHT_VERSION" in pins, "PLAYWRIGHT_BROWSERS" in pins, name)
            if {"RUST_COMPONENTS", "RUST_TARGETS", "WASM_BINDGEN_VERSION"} & set(pins):
                self.assertIn("RUST_TOOLCHAIN", pins, name)
            self.assertEqual("SWIFT_VERSION" in pins, "SWIFT_SHA256" in pins, name)
            if "SWIFT_SHA256" in pins:
                self.assertRegex(pins["SWIFT_SHA256"], r"^[0-9a-f]{64}$", name)
            self.assertIn(repo, repos, f"{name} is for an app runner repo")
            for value in pins.values():
                self.assertRegex(value, r"^[A-Za-z0-9][A-Za-z0-9._:/@+,-]{0,199}$", "image_builder.py's VERSION_VALUE")

    def test_a_script_several_images_share_is_packaged_once(self):
        self.assertIn("for_each = toset([for image in local.runner_app_images : image.script])", IMAGE_TF)


class GitRetryTests(unittest.TestCase):
    """install_git_retry's git against a real git server that accepts a fetch and then sends nothing."""

    def clone_with_stalls(self, stalls, *args, pre_args=(), stdin=None, fd3_text=None):
        """A blob-less fetch, then a checkout whose blob download stalls `stalls` times. -> (result, fetches, files)"""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp), "GIT_CONFIG_NOSYSTEM": "1"}

        def git(*args, cwd, program="/usr/bin/git", stdin=None, **extra):
            return subprocess.run([program, *args], cwd=cwd, env={**env, **extra}, input=stdin, capture_output=True, text=True,
                                  timeout=120)  # the hang guard: without the limit the stalled checkout never ends

        origin = tmp / "origin"
        git("init", "-q", "-b", "main", str(origin), cwd=tmp).check_returncode()
        (origin / "file").write_text("contents\n")
        for setup in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
                     ["config", "uploadpack.allowFilter", "true"], ["config", "uploadpack.allowAnySHA1InWant", "true"]):
            git(*setup, cwd=origin).check_returncode()
        script = (f"set -euo pipefail\nexport IMAGE_SCRIPT_FUNCTIONS_ONLY=1 GIT_RETRY_DIR={tmp}/bin "
                  f"RUNNER_PATH_FILE={tmp}/path\nsource {NODE_WEB_SCRIPT}\ninstall_git_retry\n")
        subprocess.run(["bash", "-c", script], check=True, timeout=60, env=env)
        self.assertEqual((tmp / "path").read_text(), f"{tmp}/bin\n")
        fetches, release = [], threading.Event()

        class Server(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.answer(b"")

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                raw = gzip.decompress(body) if self.headers.get("Content-Encoding") == "gzip" else body
                if b"command=fetch" in raw:
                    fetches.append(None)
                    if 1 < len(fetches) <= 1 + stalls:  # the first fetch brings the commit; then the blobs stall
                        release.wait()
                        return
                self.answer(body)

            def answer(self, body):
                path, _, query = self.path.partition("?")
                out = subprocess.run(["/usr/bin/git", "http-backend"], input=body, capture_output=True, env={
                    **env, "GIT_PROJECT_ROOT": str(tmp), "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path,
                    "QUERY_STRING": query, "REQUEST_METHOD": self.command, "CONTENT_LENGTH": str(len(body)),
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", "")}).stdout
                head, _, rest = out.partition(b"\r\n\r\n")
                headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n"))
                self.send_response(int(headers.pop("Status", "200").split()[0]))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(rest)))
                self.end_headers()
                self.wfile.write(rest)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(release.set)
        work = tmp / "work"
        git("init", "-q", str(work), cwd=tmp).check_returncode()
        git("remote", "add", "origin", f"http://127.0.0.1:{server.server_port}/origin", cwd=work).check_returncode()
        wrapper = str(tmp / "bin" / "git")
        git("-c", "protocol.version=2", "fetch", "--filter=blob:none", "origin", "main", cwd=work,
            program=wrapper).check_returncode()
        if fd3_text is not None:
            fd3_path = tmp / "paths.txt"
            fd3_path.write_text(fd3_text)
            cmd = [wrapper, *pre_args, "checkout", "--force", "FETCH_HEAD", *args]
            out = subprocess.run(
                ["bash", "-c", '"$@" 3<"$FD3_FILE"', "bash", *cmd],
                cwd=work, env={**env, "GIT_HTTP_LOW_SPEED_TIME": "2", "FD3_FILE": str(fd3_path)},
                capture_output=True, text=True, timeout=120,
            )
        else:
            out = git(*pre_args, "checkout", "--force", "FETCH_HEAD", *args, cwd=work, program=wrapper, stdin=stdin,
                      GIT_HTTP_LOW_SPEED_TIME="2")
        return out, len(fetches), sorted(p.name for p in work.iterdir() if p.name != ".git")

    def test_a_checkout_whose_download_stalls_is_ended_and_tried_again(self):
        out, fetches, files = self.clone_with_stalls(1)
        self.assertEqual((out.returncode, fetches, files), (0, 3, ["file"]), out.stderr)
        self.assertIn("Operation too slow", out.stderr)

    def test_a_download_that_always_stalls_ends_red_after_three_attempts(self):
        out, fetches, files = self.clone_with_stalls(99)
        self.assertEqual((out.returncode, fetches, files), (128, 4, []), out.stderr)

    def test_a_command_that_reads_stdin_is_ended_but_not_run_again(self):
        for flag in (("--pathspec-from-file=-",), ("--pathspec-from-file", "-")):
            with self.subTest(flag=flag):
                out, fetches, _ = self.clone_with_stalls(1, *flag, stdin="file\n")
                self.assertEqual(fetches, 2, out.stderr)
                self.assertNotEqual(out.returncode, 0)

    def test_top_level_config_env_option_still_retries_a_stalled_checkout(self):
        out, fetches, files = self.clone_with_stalls(
            1, pre_args=("--config-env", "http.lowSpeedTime=GIT_HTTP_LOW_SPEED_TIME")
        )
        self.assertEqual((out.returncode, fetches, files), (0, 3, ["file"]), out.stderr)

    def test_caller_descriptor_3_is_preserved_for_git(self):
        out, fetches, files = self.clone_with_stalls(0, "--pathspec-from-file=/dev/fd/3", fd3_text="file\n")
        self.assertEqual((out.returncode, fetches, files), (0, 2, ["file"]), out.stderr)


class DolphinFcvmImageScriptTests(unittest.TestCase):
    """runner-app/images/dolphin-labs-fcvm-runner.sh run against local fixtures and stubs."""

    def fixture(self, *, arch="aarch64", corrupt_kernel=False, corrupt_rustup=False, wrong_version=False):
        tmp = Path(tempfile.mkdtemp(prefix="fcvm-image-script."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        served = tmp / "served"
        kernel_dir = served / "ejc3/fcvm/releases/download/kernel-rel"
        kernel_dir.mkdir(parents=True)
        kernel_file = kernel_dir / "vmlinux-test.bin"
        kernel_file.write_bytes(b"fake-arm64-vmlinux-payload\n")
        kernel_sha = "0" * 64 if corrupt_kernel else hashlib.sha256(kernel_file.read_bytes()).hexdigest()

        rustup_dir = served / "rustup/1.29.4/aarch64-unknown-linux-gnu"
        rustup_dir.mkdir(parents=True)
        rustup_init = rustup_dir / "rustup-init"
        rustup_init.write_text(
            '#!/bin/bash\nset -euo pipefail\nmkdir -p "$HOME/.cargo/bin"\n'
            'echo "rustup-init $*" >> "$LOG"\n'
            'cat > "$HOME/.cargo/bin/rustup" <<\'EOF\'\n#!/bin/bash\necho "rustup $*" >> "$LOG"\nEOF\n'
            'cat > "$HOME/.cargo/bin/cargo" <<\'EOF\'\n#!/bin/bash\nset -euo pipefail\n'
            'echo "cargo $*" >> "$LOG"\n'
            'if [[ "$*" == *"-p fcvm"* ]]; then\n'
            '  mkdir -p target/release\n'
            f'  cat > target/release/fcvm <<\'BIN\'\n#!/bin/bash\n'
            f'if [ "${{1:-}}" = "--version" ]; then echo "fcvm {"9.9.9" if wrong_version else "0.1.0"}"; exit 0; fi\n'
            'echo "fcvm $*" >> "$LOG"\n'
            'if [ "${1:-}" = "setup" ] && [ "${2:-}" = "--generate-config" ]; then\n'
            '  mkdir -p "$FCVM_CONFIG_DIR/fcvm"\n'
            '  printf \'[paths]\\ndata_dir = "/mnt/fcvm-btrfs"\\nassets_dir = "/mnt/fcvm-btrfs"\\n\' > "$FCVM_CONFIG_DIR/fcvm/rootfs-config.toml"\n'
            '  exit 0\n'
            'fi\n'
            'if [ "${1:-}" = "setup" ] && [ "${2:-}" = "--runner-bundle" ]; then\n'
            '  cfg=""; for ((i=1; i<=$#; i++)); do if [ "${!i}" = "--config" ]; then j=$((i+1)); cfg="${!j}"; fi; done\n'
            '  assets=$(awk -F\'"\' \'/^assets_dir/ { print $2 }\' "$cfg")\n'
            '  mkdir -p "$assets/initrd" "$assets/kernels" "$3"\n'
            '  echo "initrd-data" > "$assets/initrd/fc-agent.img"\n'
            '  echo "kernel-data" > "$assets/kernels/vmlinux.bin"\n'
            '  exit 0\n'
            'fi\n'
            'BIN\n'
            '  chmod +x target/release/fcvm\n'
            'elif [[ "$*" == *"-p fc-agent"* ]]; then\n'
            '  mkdir -p target/aarch64-unknown-linux-musl/release\n'
            '  printf "#!/bin/sh\\necho fc-agent\\n" > target/aarch64-unknown-linux-musl/release/fc-agent\n'
            '  chmod +x target/aarch64-unknown-linux-musl/release/fc-agent\n'
            'fi\nEOF\n'
            'chmod +x "$HOME/.cargo/bin/rustup" "$HOME/.cargo/bin/cargo"\n'
        )
        rustup_sha = "f" * 64 if corrupt_rustup else hashlib.sha256(rustup_init.read_bytes()).hexdigest()

        # Local git repo for ejc3/fcvm so `git fetch` checks out a real commit SHA offline.
        repo_dir = served / "ejc3/fcvm.git"
        repo_dir.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
        (repo_dir / "README.md").write_text("fcvm fixture\n")
        env_git = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, env=env_git)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "pin"], check=True, env=env_git)
        commit_sha = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

        (tmp / "bin").mkdir()
        (tmp / "bin" / "uname").write_text(f"#!/bin/bash\necho {arch}\n")
        (tmp / "bin" / "curl").write_text(
            '#!/bin/bash\nout=; url=\nwhile [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift 2;; --retry) shift 2;; '
            '-*) shift;; *) url=$1; shift;; esac; done\n'
            f'file={served}/${{url#https://mirror.example/}}\n[ -f "$file" ] || exit 22\n'
            'if [ -n "$out" ]; then cp "$file" "$out"; else cat "$file"; fi\n'
        )
        (tmp / "bin" / "sudo").write_text('#!/bin/bash\nwhile [[ $1 == -* ]]; do [ "$1" = -u ] && shift; shift; done\nexec "$@"\n')
        (tmp / "bin" / "chown").write_text("#!/bin/bash\nexit 0\n")
        (tmp / "bin" / "usermod").write_text('#!/bin/bash\necho "usermod $*" >> "$LOG"\n')
        for f in ("uname", "curl", "sudo", "chown", "usermod"):
            (tmp / "bin" / f).chmod(0o755)
        return tmp, commit_sha, kernel_sha, rustup_sha

    def run_steps(self, tmp, steps, **pins):
        env_lines = "\n".join(f"export {k}={v!r}" for k, v in pins.items())
        script = (
            f"set -euo pipefail\nexport IMAGE_SCRIPT_FUNCTIONS_ONLY=1 TMPDIR={tmp}\n"
            f"{env_lines}\nsource {FCVM_SCRIPT}\n{steps}\n"
        )
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            env={"PATH": f"{tmp / 'bin'}:/usr/bin:/bin", "HOME": str(tmp / "home"), "LOG": str(tmp / "run.log")},
        )

    def test_kernel_build_stamp_sysctls_udev_subuid_and_config_assets_match_fcvm_setup_host(self):
        tmp, commit_sha, kernel_sha, rustup_sha = self.fixture()
        (tmp / "etc").mkdir()
        (tmp / "etc" / "subuid").write_text("ubuntu:100000:65536\n")
        (tmp / "etc" / "subgid").write_text("ubuntu:100000:65536\n")
        pins = {
            "FCVM_VERSION": "0.1.0",
            "FCVM_REPO": "ejc3/fcvm",
            "FCVM_COMMIT": commit_sha,
            "FCVM_RUST_TOOLCHAIN": "1.100.1",
            "RUSTUP_INIT_VERSION": "1.29.4",
            "RUSTUP_INIT_SHA256": rustup_sha,
            "KERNEL_RELEASE": "kernel-rel",
            "KERNEL_ASSET": "vmlinux-test.bin",
            "KERNEL_SHA256": kernel_sha,
            "GITHUB_MIRROR": f"file://{tmp / 'served'}",
            "RUSTUP_ARCHIVE_MIRROR": "https://mirror.example/rustup",
            "FCVM_BIN": str(tmp / "usr/local/bin/fcvm"),
            "KERNEL_PATH": str(tmp / "opt/fcvm/vmlinux"),
            "CONFIG_PATH": str(tmp / "etc/fcvm/rootfs-config.toml"),
            "PREBAKED_ASSETS_DIR": str(tmp / "opt/fcvm/assets"),
            "RUNNER_HOME": str(tmp / "home"),
            "RUNNER_PATH_FILE": str(tmp / "etc/github-app-runner/path"),
            "FUSE_CONF": str(tmp / "etc/fuse.conf"),
            "SYSCTL_FILE": str(tmp / "etc/sysctl.d/99-fcvm.conf"),
            "UDEV_RULE_FILE": str(tmp / "etc/udev/rules.d/99-fcvm-userfaultfd.rules"),
            "SUBUID_FILE": str(tmp / "etc/subuid"),
            "SUBGID_FILE": str(tmp / "etc/subgid"),
        }
        # install_kernel uses curl against https://mirror.example, install_rust_and_fcvm uses git against file://
        out_k = self.run_steps(tmp, "install_kernel", **{**pins, "GITHUB_MIRROR": "https://mirror.example"})
        self.assertEqual(out_k.returncode, 0, out_k.stderr)
        self.assertEqual((tmp / "opt/fcvm/vmlinux").read_bytes(), b"fake-arm64-vmlinux-payload\n")

        out = self.run_steps(
            tmp,
            "install_rust_and_fcvm\nconfigure_host_sysctls_and_identity\nconfigure_fcvm_config_and_assets",
            **pins,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        fcvm_bin = tmp / "usr/local/bin/fcvm"
        agent_bin = tmp / "usr/local/bin/fc-agent"
        self.assertTrue(fcvm_bin.is_file() and agent_bin.is_file())
        expected_stamp = (
            f"{commit_sha} {hashlib.sha256(fcvm_bin.read_bytes()).hexdigest()} "
            f"{hashlib.sha256(agent_bin.read_bytes()).hexdigest()}\n"
        )
        self.assertEqual((tmp / "opt/fcvm/.fcvm-install-stamp").read_text(), expected_stamp)
        self.assertIn(f"{tmp / 'home'}/.cargo/bin", (tmp / "etc/github-app-runner/path").read_text())

        sysctl_text = (tmp / "etc/sysctl.d/99-fcvm.conf").read_text()
        for line in (
            "kernel.apparmor_restrict_unprivileged_userns = 0",
            "kernel.unprivileged_userns_clone = 1",
            "vm.unprivileged_userfaultfd = 1",
            "net.ipv4.conf.all.forwarding = 1",
            "net.ipv4.ping_group_range = 0 2147483647",
        ):
            self.assertIn(line, sysctl_text)
        self.assertEqual((tmp / "etc/udev/rules.d/99-fcvm-userfaultfd.rules").read_text(), 'KERNEL=="userfaultfd", MODE="0666"\n')
        self.assertIn("user_allow_other", (tmp / "etc/fuse.conf").read_text())

        log = (tmp / "run.log").read_text()
        self.assertIn("usermod --add-subuids 196608-262143 runner", log)
        self.assertIn("usermod --add-subgids 196608-262143 runner", log)
        self.assertIn("cargo +1.100.1 build --locked --release -p fc-agent --target aarch64-unknown-linux-musl", log)

        cfg_text = (tmp / "etc/fcvm/rootfs-config.toml").read_text()
        self.assertIn('assets_dir = "/mnt/btrfs/fcvm-assets"', cfg_text)
        self.assertIn('data_dir = "/mnt/btrfs/fcvm-scratch"', cfg_text)
        self.assertTrue((tmp / "opt/fcvm/assets/initrd/fc-agent.img").is_file())
        self.assertTrue((tmp / "opt/fcvm/assets/kernels/vmlinux.bin").is_file())

    def test_corrupt_kernel_corrupt_rustup_wrong_arch_and_version_mismatch_fail_closed(self):
        tmp, commit_sha, kernel_sha, rustup_sha = self.fixture(corrupt_kernel=True)
        out = self.run_steps(
            tmp, "install_kernel",
            FCVM_REPO="ejc3/fcvm", KERNEL_RELEASE="kernel-rel", KERNEL_ASSET="vmlinux-test.bin",
            KERNEL_SHA256=kernel_sha, GITHUB_MIRROR="https://mirror.example", KERNEL_PATH=str(tmp / "opt/fcvm/vmlinux"),
        )
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse((tmp / "opt/fcvm/vmlinux").exists())

        tmp2, commit2, _, rustup_sha2 = self.fixture(corrupt_rustup=True)
        out2 = self.run_steps(
            tmp2, "install_rust_and_fcvm",
            FCVM_VERSION="0.1.0", FCVM_REPO="ejc3/fcvm", FCVM_COMMIT=commit2, FCVM_RUST_TOOLCHAIN="1.100.1",
            RUSTUP_INIT_VERSION="1.29.4", RUSTUP_INIT_SHA256=rustup_sha2,
            RUSTUP_ARCHIVE_MIRROR="https://mirror.example/rustup", RUNNER_HOME=str(tmp2 / "home"),
        )
        self.assertNotEqual(out2.returncode, 0)

        tmp3, commit3, _, rustup_sha3 = self.fixture(arch="x86_64")
        out3 = self.run_steps(tmp3, "verify_host_arch")
        self.assertNotEqual(out3.returncode, 0)
        self.assertIn("expected arm64", out3.stderr)

        x86 = self.run_steps(tmp3, 'verify_host_arch && echo "$MUSL_TARGET"', EXPECTED_ARCH="x86_64")
        self.assertEqual(x86.stdout.strip(), "x86_64-unknown-linux-musl", x86.stderr)

        tmp4, commit4, _, rustup_sha4 = self.fixture(wrong_version=True)
        out4 = self.run_steps(
            tmp4, "install_rust_and_fcvm",
            FCVM_VERSION="0.1.0", FCVM_REPO="ejc3/fcvm", FCVM_COMMIT=commit4, FCVM_RUST_TOOLCHAIN="1.100.1",
            RUSTUP_INIT_VERSION="1.29.4", RUSTUP_INIT_SHA256=rustup_sha4,
            GITHUB_MIRROR=f"file://{tmp4 / 'served'}", RUSTUP_ARCHIVE_MIRROR="https://mirror.example/rustup",
            FCVM_BIN=str(tmp4 / "usr/local/bin/fcvm"), KERNEL_PATH=str(tmp4 / "opt/fcvm/vmlinux"),
            RUNNER_HOME=str(tmp4 / "home"), RUNNER_PATH_FILE=str(tmp4 / "etc/path"),
        )
        self.assertNotEqual(out4.returncode, 0)
        self.assertIn("does not match pinned 0.1.0", out4.stderr)

    def test_script_is_valid_and_matches_runner_app_image_tf_pins(self):
        subprocess.run(["bash", "-n", str(FCVM_SCRIPT)], check=True)
        text = FCVM_SCRIPT.read_text()
        needed = set(re.findall(r'"\$\{([A-Z0-9_]+):\?\}"', text))
        entry = re.search(
            r'^    "dolphin-labs-fcvm-runner" = \{\n(.*?)\n      versions = \{\n(.*?)\n      \}',
            IMAGE_TF, re.M | re.S,
        )
        self.assertIsNotNone(entry)
        self.assertIn('arch   = "arm64"', entry.group(1))
        self.assertIn('script = "dolphin-labs-fcvm-runner.sh"', entry.group(1))
        pins = dict(re.findall(r'^\s+([A-Z0-9_]+)\s+= "([^"]*)"', entry.group(2), re.M))
        self.assertEqual(set(pins), needed)
        self.assertRegex(pins["FCVM_COMMIT"], r"^[0-9a-f]{40}$")
        self.assertRegex(pins["KERNEL_SHA256"], r"^[0-9a-f]{64}$")
        self.assertRegex(pins["RUSTUP_INIT_SHA256"], r"^[0-9a-f]{64}$")
        for value in pins.values():
            self.assertRegex(value, r"^[A-Za-z0-9][A-Za-z0-9._:/@+,-]{0,199}$")
        self.assertIn('sudo -u "$RUNNER_USER" -H git -C "$src_dir" rev-parse HEAD', text,
                      "rev-parse must run as the checkout owner to avoid Git dubious-ownership errors")


    def pins(self, name):
        entry = re.search(r'^    "' + name + r'" = \{\n(.*?)\n      \}', IMAGE_TF, re.M | re.S).group(1)
        return dict(re.findall(r'^\s+(\w+)\s+= "([^"]*)"', entry, re.M))

    def test_the_packing_hosts_image_has_the_snapshot_fcvm_and_its_own_kernel(self):
        packing, lane, x86 = (self.pins(f"dolphin-labs-{name}")
                              for name in ("packing-host", "fcvm-runner", "nested-runner"))
        self.assertEqual((packing["arch"], packing["script"]), ("arm64", "dolphin-labs-fcvm-runner.sh"))
        self.assertEqual(packing["FCVM_COMMIT"], x86["FCVM_COMMIT"], "one fcvm packs and starts the snapshots")
        self.assertEqual(packing["RUSTUP_INIT_SHA256"], lane["RUSTUP_INIT_SHA256"])
        self.assertIn("-aarch64-", packing["KERNEL_RELEASE"])
        self.assertEqual(packing["KERNEL_ASSET"], packing["KERNEL_RELEASE"].replace("kernel-", "vmlinux-", 1) + ".bin")
        self.assertRegex(packing["KERNEL_SHA256"], r"^[0-9a-f]{64}$")

    def test_an_images_own_packages_are_installed(self):
        for extra, want in (("nftables,jq", ["nftables", "jq"]), ("", [])):
            out = subprocess.run(
                ["bash", "-c", 'source "$1"; apt-get() { echo "$*"; }; install_packages', "_", str(FCVM_SCRIPT)],
                capture_output=True, text=True, timeout=30,
                env={**os.environ, "IMAGE_SCRIPT_FUNCTIONS_ONLY": "1", "EXTRA_APT_PACKAGES": extra})
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(out.stdout.split("ca-certificates", 1)[1].split(), want)


class BundledImagesConfigTests(unittest.TestCase):
    def test_reads_bundled_images_json_when_env_absent(self):
        mod, _ = load_builder()
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "images.json").write_text(json.dumps(IMAGES))
            with unittest.mock.patch.dict(os.environ, {}, clear=False), unittest.mock.patch.object(mod, "HERE", tmp):
                os.environ.pop("IMAGES", None)
                self.assertEqual(mod.images_config(), IMAGES)


class TerraformTests(unittest.TestCase):
    def block(self, kind, name, text=IMAGE_TF):
        return re.search(r'^resource "' + kind + r'" "' + name + r'" \{\n.*?^\}', text, re.M | re.S).group()

    def statement(self, policy, sid):
        return re.search(r'Sid\s+= "' + sid + r'"(.*?)\n      \}', policy, re.S).group(1)

    def test_the_pins_say_what_they_must_match(self):
        pins = IMAGE_TF[IMAGE_TF.index('"imagine-runner" = {'):IMAGE_TF.index("versions = {")]
        for source in ("rust-toolchain.toml", ".github/workflows/ci.yml", "web/package.json", "private"):
            self.assertIn(source, pins)
        self.assertIn('RUST_TOOLCHAIN     = "1.93.0"', IMAGE_TF)

    def test_weekly_and_on_demand_builds_and_a_five_minute_advance_one_at_a_time(self):
        weekly = self.block("aws_cloudwatch_event_rule", "runner_app_image_weekly")
        self.assertIn('schedule_expression = "cron(0 9 ? * MON *)"', weekly)
        self.assertIn("input = jsonencode({ build = true })", self.block("aws_cloudwatch_event_target", "runner_app_image_weekly"))
        self.assertIn('schedule_expression = "rate(5 minutes)"', self.block("aws_cloudwatch_event_rule", "runner_app_image_advance"))
        self.assertIn("input = jsonencode({})", self.block("aws_cloudwatch_event_target", "runner_app_image_advance"))
        fn = self.block("aws_lambda_function", "runner_app_image")
        self.assertIn("reserved_concurrent_executions = 1", fn)
        self.assertIn("variables = local.runner_app_image_env", fn)
        self.assertIn("length(jsonencode(local.runner_app_image_env)) <= 4096", fn)
        self.assertIn('KEEP_IMAGES       = "3"', IMAGE_TF)
        self.assertIn('filename = "images.json"', IMAGE_TF)
        self.assertIn('alarm_name          = "github-app-runner-image-errors"', self.block("aws_cloudwatch_metric_alarm", "runner_app_image_errors"))
        self.assertIn('--payload \'{"build": ["imagine-runner"]}\'', IMAGE_TF, "the on-demand call is written down")

    def test_the_functions_describe_calls_stay_in_us_west_1_and_the_copy_regions(self):
        # Describe calls take no resource ARN, so without the region condition the role could list every region.
        policy = self.block("aws_iam_role_policy", "runner_app_image_lambda")
        describe = self.statement(policy, "Describe")
        self.assertIn('"aws:RequestedRegion" = concat(["us-west-1"], local.runner_app_image_copy_regions)', describe)
        app_tf = (ROOT / "runner-app.tf").read_text()
        self.assertIn("runner_app_image_copy_regions = [for r in local.runner_app_regions : r if r != local.runner_control_region]", app_tf)

    def test_the_builder_host_can_only_report_complete(self):
        policy = self.block("aws_iam_role_policy", "runner_app_image_builder")
        allows = re.findall(r'Effect\s*=\s*"Allow"\s*\n\s*Action\s*=\s*("[^"]*"|\[[^\]]*\])', policy)
        self.assertEqual(allows, ['"ec2:CreateTags"'])
        self.assertIn('"aws:RequestTag/BuildStatus" = "complete"', policy)
        self.assertIn('"aws:TagKeys" = ["BuildStatus"]', policy)
        self.assertRegex(policy, r'"ec2:ResourceTag/Name"\s+= local.runner_app_image_builder')
        self.assertNotRegex(IMAGE_TF, r'aws_iam_role_policy_attachment"\s+"runner_app_image_builder', "no managed policies")

    def test_the_function_builds_only_from_canonical_and_retires_only_its_own_images(self):
        policy = self.block("aws_iam_role_policy", "runner_app_image_lambda")
        resolve = self.statement(policy, "ResolveUbuntuImage")
        self.assertIn("ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id", resolve)
        self.assertIn("ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id", resolve)
        launch_image = self.statement(policy, "BuildFromCanonicalImagesOnly")
        self.assertIn('"ec2:Owner" = [local.runner_app_ami_owner, "amazon"]', launch_image)
        self.assertEqual(len(re.findall(r'Action\s+= "ec2:RunInstances"\n\s+Resource\s+= "arn:aws:ec2:us-west-1::image/\*"', policy)), 1)
        builder_ = self.statement(policy, "LaunchNamedBuilder")
        for needed in ('"aws:RequestTag/Name"    = local.runner_app_image_builder', '"ec2:InstanceType"       = local.runner_app_image_builder_types',
                       '"ec2:MetadataHttpTokens" = "required"', '"ec2:InstanceProfile" = aws_iam_instance_profile.runner_app_image_builder[0].arn'):
            self.assertIn(needed, builder_)
        self.assertIn('"aws:RequestTag/Purpose" = local.runner_app_image_purpose', self.statement(policy, "CreateTaggedImage"))
        retire = self.statement(policy, "RetireOwnImagesOnly")
        self.assertIn('["ec2:DeregisterImage", "ec2:DeleteSnapshot"]', retire)
        self.assertIn('"aws:ResourceTag/Purpose" = local.runner_app_image_purpose', retire)
        self.assertIn('"aws:ResourceTag/Name" = local.runner_app_image_builder', self.statement(policy, "ImageTerminateAndReadBuildersOnly"))
        self.assertIn("NotResource = aws_iam_role.runner_app_image_builder[0].arn", policy)
        self.assertIn('"ec2:CreateAction" = ["RunInstances", "CreateImage", "CopyImage"]', self.statement(policy, "DenyTagChangesOutsideCreation"))
        for broad in ('"ec2:*"', '"iam:*"', "secretsmanager", "AdministratorAccess"):
            self.assertNotIn(broad, policy)

    def test_one_purpose_tag_everywhere_and_never_fcvms(self):
        self.assertIn('runner_app_image_purpose           = "github-app-runner-image"', IMAGE_TF)
        builder_src = BUILDER_PY.read_text()
        app_src = (ROOT / "runner-app" / "app_runner.py").read_text()
        self.assertIn("PURPOSE = 'github-app-runner-image'", builder_src)
        self.assertIn("IMAGE_PURPOSE = 'github-app-runner-image'", app_src)
        self.assertIn('runner_app_image_builder           = "github-app-runner-image-builder"', IMAGE_TF)
        self.assertIn("BUILDER = 'github-app-runner-image-builder'", builder_src)
        # fcvm's builder reaps stray ami-builder-temp hosts and its launcher and the Ohio replicator take Purpose=github-runner.
        self.assertNotIn("ami-builder-temp", IMAGE_TF + builder_src)


def load_copying_builder(copy_regions=("us-east-2",)):
    """The builder with one fake EC2 per region: us-west-1 (where images are built) and each copy region."""
    clients = {"us-west-1": FakeEC2(), **{r: FakeEC2() for r in copy_regions}}
    ssm = FakeSSM()
    with unittest.mock.patch.dict(os.environ, {"COPY_REGIONS": json.dumps(list(copy_regions))}):
        mod, _ = load_builder()
    # load_builder's boto3 returns one fake for every region: swap in the per-region ones the module made clients for.
    mod.ec2, mod.ssm = clients["us-west-1"], ssm
    mod.copy_ec2 = {r: clients[r] for r in copy_regions}
    return mod, clients


def copy_of(image_id, source, created, state="available", name="imagine-runner"):
    # A copy carries its source's AMI name (image(): "<name>-<source id>"), as CopyImage is called with it.
    return {"ImageId": image_id, "Name": f"{name}-{source}", "OwnerId": ACCOUNT, "CreationDate": created, "State": state,
            "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"SnapshotId": "snap-" + image_id[4:]}}],
            "Tags": tags(Purpose=PURPOSE, Image=name, Repo="ejc3/imagine", SourceImageId=source, SourceRegion="us-west-1")}


class CopyTests(unittest.TestCase):
    """Every build is copied to the app runners' other regions, and each region keeps its own newest KEEP_IMAGES."""

    def test_the_newest_build_is_copied_to_each_copy_region_tagged_as_the_controller_launches_and_prune_deletes(self):
        mod, ec2 = load_copying_builder(("us-east-2", "us-east-1"))
        ec2["us-west-1"].images = [image("ami-old", "2026-10-12T09:00:00Z"), image("ami-new", "2026-10-19T09:00:00Z")]
        result, log, error = call(mod, {})
        self.assertIsNone(error, log)
        for region in ("us-east-2", "us-east-1"):
            (kw,) = ec2[region].copies
            self.assertEqual((kw["SourceImageId"], kw["SourceRegion"]), ("ami-new", "us-west-1"), "the newest only")
            specs = {t["ResourceType"]: {x["Key"]: x["Value"] for x in t["Tags"]} for t in kw["TagSpecifications"]}
            self.assertEqual(set(specs), {"image", "snapshot"})
            for kind in ("image", "snapshot"):
                self.assertEqual({k: specs[kind][k] for k in ("Purpose", "Image", "Repo")},
                                 {"Purpose": PURPOSE, "Image": "imagine-runner", "Repo": "ejc3/imagine"}, kind)
            self.assertEqual(specs["image"]["SourceImageId"], "ami-new")
            self.assertNotIn("CopyImageTags", kw, "the tags are named, so the IAM request-tag condition sees them")
        self.assertEqual(getattr(ec2["us-west-1"], "copies", []), [], "nothing is copied into the build region")

    def test_a_copy_on_its_way_or_done_is_not_made_again(self):
        for state in ("pending", "available"):
            mod, ec2 = load_copying_builder()
            ec2["us-west-1"].images = [image("ami-new", "2026-10-19T09:00:00Z")]
            ec2["us-east-2"].images = [copy_of("ami-cp", "ami-new", "2026-10-19T10:00:00Z", state)]
            _, log, error = call(mod, {})
            self.assertIsNone(error, log)
            self.assertEqual(getattr(ec2["us-east-2"], "copies", []), [], state)

    def test_an_unavailable_build_is_not_copied(self):
        mod, ec2 = load_copying_builder()
        ec2["us-west-1"].images = [image("ami-new", "2026-10-19T09:00:00Z", state="pending")]
        _, log, error = call(mod, {})
        self.assertIsNone(error, log)
        self.assertEqual(getattr(ec2["us-east-2"], "copies", []), [])

    def test_a_failed_copy_is_reported_copied_again_and_deregistered(self):
        mod, ec2 = load_copying_builder()
        ec2["us-west-1"].images = [image("ami-new", "2026-10-19T09:00:00Z")]
        ec2["us-east-2"].images = [copy_of("ami-bad", "ami-new", "2026-10-19T10:00:00Z", "failed")]
        _, log, error = call(mod, {})
        self.assertIsInstance(error, mod.BuildFailed, "a failed copy fails the run, so the error alarm sees it")
        self.assertIn("ami-bad", str(error))
        self.assertEqual(len(ec2["us-east-2"].copies), 1, "and it is copied again, under the name the failed copy held")
        self.assertIn("ami-bad", ec2["us-east-2"].deregistered)
        self.assertIn("snap-bad", ec2["us-east-2"].deleted_snapshots)

    def test_each_copy_region_keeps_its_own_newest_three(self):
        mod, ec2 = load_copying_builder()
        ec2["us-west-1"].images = [image("ami-w%d" % d, "2026-10-%02dT09:00:00Z" % d) for d in (5, 12, 19)]
        ec2["us-east-2"].images = [copy_of("ami-e%d" % d, "ami-w%d" % d, "2026-10-%02dT10:00:00Z" % d) for d in (1, 5, 12, 19)]
        _, log, error = call(mod, {})
        self.assertIsNone(error, log)
        self.assertEqual(ec2["us-east-2"].deregistered, ["ami-e1"])
        self.assertEqual(ec2["us-east-2"].deleted_snapshots, ["snap-e1"])
        self.assertEqual(ec2["us-west-1"].deregistered, [])

    def test_without_copy_regions_nothing_is_read_or_copied_anywhere_else(self):
        mod, _ = load_builder()
        self.assertEqual(mod.copy_ec2, {})
        with unittest.mock.patch.dict(os.environ, {"COPY_REGIONS": json.dumps(["us-west-1"])}):
            mod, _ = load_builder()
        self.assertEqual(mod.copy_ec2, {}, "the build region is never its own copy region")

    def test_terraform_gives_the_copy_regions_and_grants_the_copy_there_alone(self):
        image_tf = IMAGE_TF
        self.assertIn("COPY_REGIONS      = jsonencode(local.runner_app_image_copy_regions)", image_tf)
        policy = re.search(r'^resource "aws_iam_role_policy" "runner_app_image_lambda" \{\n.*?^\}', image_tf, re.M | re.S).group()
        def statement(sid):
            return re.search(r'Sid\s+= "' + sid + r'"(.*?)\n      \}', policy, re.S).group(1)
        copy = statement("CopyTaggedImageIntoCopyRegions")
        self.assertIn('Action   = ["ec2:CopyImage", "ec2:CreateTags"]', copy)
        self.assertIn('flatten([for r in local.runner_app_image_copy_regions : ["arn:aws:ec2:${r}::image/*", "arn:aws:ec2:${r}::snapshot/*"]])', copy)
        self.assertIn('"aws:RequestTag/Purpose" = local.runner_app_image_purpose', copy)
        self.assertIn('"aws:RequestedRegion" = local.runner_app_image_copy_regions', copy)
        source = statement("NameTheSourceImageTheCopyReads")
        self.assertIn('Action   = "ec2:CopyImage"', source)
        self.assertIn('Resource = "arn:aws:ec2:us-west-1::image/*"', source)
        flat = lambda s: re.sub(r"\s+", " ", s)
        self.assertIn('"ec2:Owner" = data.aws_caller_identity.current.account_id', flat(source))
        self.assertIn('"aws:RequestedRegion" = local.runner_app_image_copy_regions', flat(source))
        snap = statement("NameTheSourceSnapshotsTheCopyReads")
        self.assertIn('Resource  = "arn:aws:ec2:us-west-1::snapshot/*"', snap)
        # Only this pipeline's own images and snapshots may be copied: any other (a backup's, fcvm's) would come out
        # tagged as a runner image, which LaunchPrebuiltRunnerImages trusts.
        for side in (source, snap):
            self.assertIn('"aws:ResourceTag/Purpose" = local.runner_app_image_purpose', flat(side))
        self.assertNotIn("CreateTags", source + snap, "the source side grants only the read of the copy")
        retire = statement("RetireOwnImagesOnly")
        self.assertIn('concat(["us-west-1"], local.runner_app_image_copy_regions)', retire)
        self.assertIn('"aws:ResourceTag/Purpose" = local.runner_app_image_purpose', retire)
        # Every EC2 ARN is us-west-1's (the build region) or a copy region's: none for any other region.
        regions = set(re.findall(r'arn:aws:ec2:([^:"]*):', policy))
        self.assertEqual(regions, {"us-west-1", "${r}"})


if __name__ == "__main__":
    unittest.main(buffer=True)
