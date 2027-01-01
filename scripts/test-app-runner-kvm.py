#!/usr/bin/env python3
"""Opt-in bare-metal arm64 KVM runner lane for dolphin-labs-hq/dolphin-labs (ejc3/aws#1380).

Verifies label routing, single-repo isolation, dedicated concurrency cap and cross-Lambda mutex,
ARM64 metal Spot pool selection (c7gd/m7gd/r7gd.metal across Ohio primary and us-west-1 fallback),
credential isolation (never /github-runner/pat), bootstrap host preparation (/dev/kvm, Btrfs NVMe,
sized tmpfs, delegated cgroup v2 dolphin-ci.slice, pinned fcvm/kernel paths), and Terraform wiring.
Nothing here touches AWS or GitHub.
"""
import contextlib
import importlib.util
import io
import json
import os
import pwd
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
APP_TF = ROOT / "runner-app.tf"
REPOS_TF = ROOT / "runner-repos.tf"
BOOTSTRAP = ROOT / "runner-app" / "bootstrap.sh"
SNAPSHOT_URLS = ROOT / "runner-app" / "vm_snapshot_urls.py"

_app_spec = importlib.util.spec_from_file_location("test_app_runner_kvm_base", ROOT / "scripts" / "test-app-runner.py")
T = importlib.util.module_from_spec(_app_spec)
_app_spec.loader.exec_module(T)

_reg_spec = importlib.util.spec_from_file_location("test_app_runner_kvm_regions", ROOT / "scripts" / "test-app-runner-regions.py")
R = importlib.util.module_from_spec(_reg_spec)
_reg_spec.loader.exec_module(R)

DOLPHIN = T.DOLPHIN
FILMS = T.FILMS
IMAGINE = T.IMAGINE
COLTON = T.COLTON
KVM_LABELS = ["self-hosted", "linux", "arm64", "kvm", "fcvm"]


def load_kvm_app(kvm_max="2", *, org_group=True, regions=False):
    if regions:
        mod, ec2s, control, ssms, made = R.load()
        for region, ssm in ssms.items():
            def get_parameter(Name, WithDecryption=False, _r=region):
                if Name.endswith("/arm64/hvm/ebs-gp3/ami-id"):
                    return {"Parameter": {"Value": f"ami-canonical-arm64-{_r}"}}
                if Name.endswith("/amd64/hvm/ebs-gp3/ami-id"):
                    return {"Parameter": {"Value": f"ami-canonical-amd64-{_r}"}}
                raise AssertionError(f"unexpected SSM parameter {Name}")
            ssm.get_parameter = get_parameter
        os.environ.update(T.ENV)
        os.environ["LAUNCH_NETWORKS"] = json.dumps(R.NETWORKS)
        os.environ["REPOS"] = json.dumps(T.BUDGET_REPOS)
        os.environ["BUDGET_GROUPS"] = json.dumps(T.GROUPS)
        os.environ["DOLPHIN_KVM_MAX"] = str(kvm_max)
        if org_group:
            os.environ["DOLPHIN_POOL_GROUP_ID"] = "123"
            os.environ["DOLPHIN_POOL_REPOS"] = json.dumps([DOLPHIN, FILMS])
        return mod, ec2s, control, ssms
    app, ec2 = T.load_budget_app()
    orig_get = app.ssm._fake.get_parameter

    def get_parameter(Name, WithDecryption=False):
        if Name.endswith("/arm64/hvm/ebs-gp3/ami-id"):
            return {"Parameter": {"Value": "ami-canonical-arm64"}}
        return orig_get(Name, WithDecryption)

    app.ssm._fake.get_parameter = get_parameter
    os.environ["DOLPHIN_KVM_MAX"] = str(kvm_max)
    if org_group:
        os.environ["DOLPHIN_POOL_GROUP_ID"] = "123"
        os.environ["DOLPHIN_POOL_REPOS"] = json.dumps([DOLPHIN, FILMS])
    return app, ec2


class KvmEnvCleanup(unittest.TestCase):
    def tearDown(self):
        for key in ("DOLPHIN_KVM_MAX", "DOLPHIN_POOL_GROUP_ID", "DOLPHIN_POOL_REPOS", "LAUNCH_NETWORKS"):
            os.environ.pop(key, None)


class KvmRoutingTests(KvmEnvCleanup):
    def test_kvm_labels_route_only_dolphin_labs_and_leave_other_repos_and_non_kvm_untouched(self):
        app, _ = load_kvm_app(kvm_max="2")
        repos, _ = app.config()
        self.assertEqual(app.job_size(repos[DOLPHIN], KVM_LABELS), app.KVM_SIZE)
        self.assertEqual(app.job_size(repos[DOLPHIN], ["Self-Hosted", "Linux", "ARM64", "KVM", "FCVM"]), app.KVM_SIZE)
        # Non-KVM dolphin jobs are untouched.
        self.assertEqual(app.job_size(repos[DOLPHIN], ["self-hosted", "dolphin", "l"]), "l")
        self.assertEqual(app.job_size(repos[DOLPHIN], ["self-hosted", "Linux", "X64", "dolphin", "s"]), "s")
        # Other repos NEVER match the KVM lane.
        for other in (FILMS, IMAGINE, COLTON):
            self.assertIsNone(app.job_size(repos[other], KVM_LABELS), other)
            self.assertNotIn(app.KVM_SIZE, repos[other]["sizes"], other)
        # Fail closed on partial, extra, or internal size labels.
        for bad in (
            ["self-hosted", "linux", "arm64", "kvm"],
            ["self-hosted", "linux", "arm64", "fcvm"],
            ["self-hosted", "linux", "arm64"],
            ["self-hosted", "linux", "x64", "kvm", "fcvm"],
            ["self-hosted", "linux", "arm64", "kvm", "fcvm", "dolphin"],
            ["self-hosted", "dolphin", app.KVM_SIZE],
            ["self-hosted", "linux", "arm64", "kvm", "fcvm", "extra"],
        ):
            self.assertIsNone(app.job_size(repos[DOLPHIN], bad), bad)

    def test_kvm_lane_disabled_when_cap_is_zero_and_rejects_out_of_bounds_cap(self):
        app, _ = load_kvm_app(kvm_max="0")
        repos, _ = app.config()
        self.assertIsNone(app.job_size(repos[DOLPHIN], KVM_LABELS))
        self.assertNotIn(app.KVM_SIZE, repos[DOLPHIN]["sizes"])
        for bad in ("-1", "5"):
            with mock.patch.dict(os.environ, {"DOLPHIN_KVM_MAX": bad}):
                with self.assertRaises(RuntimeError, msg=bad):
                    app.config()


class KvmLaunchAndIsolationTests(KvmEnvCleanup):
    def test_launches_arm64_metal_spot_in_ohio_first_then_us_west_1_with_repo_registration_and_no_fcvm_pat(self):
        mod, ec2s, control, _ = load_kvm_app(kvm_max="2", regions=True)
        repos, networks = mod.config()
        cfg = repos[DOLPHIN]
        # Primary (us-east-2) has a prebuilt dolphin-labs-fcvm-runner arm64 image; ignore x86 & Purpose=github-runner.
        ec2s[R.OHIO].images = [
            T.ami("ami-fcvm-wrong", "2026-12-16T00:00:00Z", purpose="github-runner", name="dolphin-labs-fcvm-runner",
                  repo=DOLPHIN, arch="arm64"),
            T.ami("ami-x86-wrong", "2026-12-16T00:00:00Z", name="dolphin-labs-fcvm-runner", repo=DOLPHIN, arch="x86_64"),
            T.ami("ami-kvm-ohio", "2026-12-15T00:00:00Z", name="dolphin-labs-fcvm-runner", repo=DOLPHIN, arch="arm64"),
        ]
        # Ohio c7gd.metal refuses capacity -> falls through to m7gd.metal in Ohio.
        real_run = ec2s[R.OHIO].run_instances
        tried = []

        def run_ohio(**kw):
            tried.append(kw["InstanceType"])
            if kw["InstanceType"] == "c7gd.metal":
                raise T.Refused("InsufficientInstanceCapacity")
            return real_run(**kw)

        ec2s[R.OHIO].run_instances = run_ohio
        with mock.patch.object(mod, "org_pool_token", side_effect=AssertionError("KVM must not join shared org group")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                outcome, _ = mod.ensure_runner(DOLPHIN, cfg, networks, "REPO-TOKEN", "42", mod.KVM_SIZE, [])
        self.assertEqual(outcome, "launched", out.getvalue())
        self.assertEqual(tried, ["c7gd.metal", "c7gd.metal", "m7gd.metal"], "both Ohio zones, then the next type")
        (kw,) = ec2s[R.OHIO].launched
        self.assertEqual(kw["InstanceType"], "m7gd.metal")
        self.assertEqual(kw["ImageId"], "ami-kvm-ohio")
        self.assertEqual(kw["InstanceMarketOptions"], {"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time"}})
        self.assertEqual(kw["IamInstanceProfile"], {"Name": "github-app-runner-dolphin-labs-profile"})  # dolphin-labs' own
        tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}
        self.assertEqual(tags["Repo"], DOLPHIN)
        self.assertEqual(tags["Size"], mod.KVM_SIZE)
        self.assertEqual(tags["Vcpus"], "64")
        self.assertNotIn("RunnerGroup", tags, "KVM host is single-repo, never shared with sibling Dolphin repos")
        self.assertLessEqual(len(kw["UserData"]), 16 * 1024)
        script = T.launch_script(kw)
        self.assertIn("REGISTRATION='repository'", script)
        self.assertIn("LABELS='kvm,fcvm'", script)
        self.assertIn(f"REPO='{DOLPHIN}'", script)
        # Credential brokered to /github-runner/bootstrap/<id> in us-west-1 via repo registration-token, never /github-runner/pat.
        self.assertTrue(any(p == f"/repos/{DOLPHIN}/actions/runners/registration-token" for _, p, _ in mod.github.calls))
        self.assertEqual(len(control.put), 1)
        self.assertTrue(control.put[0]["Name"].startswith("/github-runner/bootstrap/i-"))

    def test_falls_back_to_canonical_arm64_and_us_west_1_when_no_prebuilt_image_and_ohio_refuses(self):
        mod, ec2s, _, _ = load_kvm_app(kvm_max="2", regions=True)
        repos, networks = mod.config()
        R.refuse_all(ec2s[R.OHIO])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            outcome, _ = mod.ensure_runner(DOLPHIN, repos[DOLPHIN], networks, "REPO-TOKEN", "43", mod.KVM_SIZE, [])
        self.assertEqual(outcome, "launched", out.getvalue())
        ohio_types = [kw["InstanceType"] for kw in ec2s[R.OHIO].attempts]
        self.assertEqual(ohio_types, [t for t in ("c7gd.metal", "m7gd.metal", "r7gd.metal") for _ in range(2)])
        (kw,) = ec2s[R.WEST].launched
        self.assertEqual(kw["InstanceType"], "c7gd.metal")
        self.assertEqual(kw["ImageId"], f"ami-canonical-arm64-{R.WEST}")

    def test_separate_kvm_cap_blocks_third_metal_host_without_blocking_non_kvm_dolphin_jobs(self):
        app, ec2 = load_kvm_app(kvm_max="2", org_group=False)
        repos, networks = app.config()
        cfg = repos[DOLPHIN]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            o1, _ = app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "101", app.KVM_SIZE, [])
            o2, _ = app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "102", app.KVM_SIZE, [])
            o3, _ = app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "103", app.KVM_SIZE, [])
            # Standard non-KVM dolphin job still launches even while KVM lane is full!
            o4, _ = app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "104", "l", [])
        self.assertEqual((o1, o2, o3, o4), ("launched", "launched", "kvm cap", "launched"), out.getvalue())
        self.assertEqual(app.REFUSALS.get("kvm-hosts"), 1)
        self.assertEqual([kw["InstanceType"] for kw in ec2.launched], ["c7gd.metal", "c7gd.metal", "c7a.8xlarge"])

    def test_an_ended_kvm_hosts_claim_does_not_hold_its_place(self):
        app, ec2 = load_kvm_app(kvm_max="1", org_group=False)
        repos, networks = app.config()
        launch = lambda job: app.ensure_runner(DOLPHIN, repos[DOLPHIN], networks, "PAT", job, app.KVM_SIZE, [])[0]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(launch("101"), "launched")
            self.assertEqual(launch("102"), "kvm cap")
            ec2.instances[-1]["State"]["Name"] = "terminated"
            self.assertIn("101", app.active_claims(DOLPHIN), "the claim outlives its host (#1465)")
            self.assertEqual(launch("102"), "launched")

    def test_reconcile_continues_launching_non_kvm_jobs_behind_capped_kvm_job_and_publishes_kvm_metric(self):
        app, ec2 = load_kvm_app(kvm_max="1", org_group=False)
        repos, networks = app.config()
        cfg = repos[DOLPHIN]
        ec2.instances.append(T.instance("i-kvm-1", DOLPHIN, "201", 5, size=app.KVM_SIZE))
        ec2.instances[-1]["Tags"].append({"Key": "Vcpus", "Value": "64"})
        app.github.runners[DOLPHIN] = {
            "i-kvm-1": {"id": 91, "name": "i-kvm-1", "busy": True, "status": "online",
                        "labels": [{"name": "kvm"}, {"name": "fcvm"}]},
            "i-kvm-dead": {"id": 92, "name": "i-kvm-dead", "busy": False, "status": "offline",
                           "labels": [{"name": "kvm"}, {"name": "fcvm"}]},
        }
        app.github.runs[(DOLPHIN, "queued")] = [500]
        app.github.jobs[500] = [
            {"id": 202, "status": "queued", "labels": KVM_LABELS},
            {"id": 203, "status": "queued", "labels": ["self-hosted", "dolphin", "s"]},
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            results = app.handler({"reconcile": True}, None)
        dolphin_result = next(r for r in results if r["repo"] == DOLPHIN)
        self.assertEqual(dolphin_result["outcomes"], {"kvm cap": 1, "launched": 1}, out.getvalue())
        self.assertEqual(dolphin_result["kvm_live"], 1)
        self.assertEqual([kw["InstanceType"] for kw in ec2.launched], ["c7a.2xlarge"])
        # Dead offline KVM runner record was swept.
        self.assertIn(("DELETE", f"/repos/{DOLPHIN}/actions/runners/92", "PAT-dolphin-labs-hq/dolphin-labs"), app.github.calls)
        # LiveKvmRunners metric published for dolphin-labs (flush_refusals publishes kvm-hosts after publish_counts).
        all_metrics = [m for _, batch in app.fake_cloudwatch.metrics for m in batch]
        kvm_metrics = [m for m in all_metrics if m["MetricName"] == "LiveKvmRunners"]
        self.assertEqual(kvm_metrics, [{
            "MetricName": "LiveKvmRunners",
            "Dimensions": [{"Name": "Repo", "Value": DOLPHIN}],
            "Value": 1,
            "Unit": "Count",
        }])
        refusals = [m for m in all_metrics if m["MetricName"] == "LaunchRefusals"]
        self.assertEqual(refusals, [{
            "MetricName": "LaunchRefusals",
            "Dimensions": [{"Name": "Reason", "Value": "kvm-hosts"}],
            "Value": 1,
            "Unit": "Count",
        }])

    def test_cross_lambda_kvm_mutex_and_unseen_claims_enforce_cap_without_overlaunching(self):
        app, ec2 = load_kvm_app(kvm_max="2", org_group=False)
        ec2.listing_lags = True
        repos, networks = app.config()
        cfg = repos[DOLPHIN]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "401", app.KVM_SIZE, [])[0], "launched")
            self.assertEqual(app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "402", app.KVM_SIZE, [])[0], "launched")
            self.assertEqual(app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "403", app.KVM_SIZE, [])[0], "kvm cap")
        self.assertEqual(len(ec2.launched), 2, "unseen kvm claims cap at 2 even before EC2 lists them")
        # Holding the __kvm__ lane mutex blocks a concurrent launch and is never counted as a job claim.
        app2, ec2_2 = load_kvm_app(kvm_max="2", org_group=False)
        repos2, networks2 = app2.config()
        self.assertIsNotNone(app2.claim(DOLPHIN, app2.KVM_LANE_CLAIM, None, kvm=True))
        self.assertEqual(app2.active_claims(DOLPHIN), {}, "__kvm__ mutex is excluded from active job claims")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app2.ensure_runner(DOLPHIN, repos2[DOLPHIN], networks2, "PAT", "404", app2.KVM_SIZE, [])[0], "kvm cap")
        self.assertEqual(ec2_2.launched, [])

    def test_kvm_mutex_refreshes_ec2_hosts_after_concurrent_launch_and_claim_retirement(self):
        app, ec2 = load_kvm_app(kvm_max="1", org_group=False)
        repos, networks = app.config()
        cfg = repos[DOLPHIN]
        real_claim = app.claim
        interleaved = {"done": False}

        def interleaving_claim(repo, job_id, vcpus, *, production=False, kvm=False):
            # Simulate another Lambda launching a KVM host AND a subsequent ensure_runner
            # retiring its claim after our initial listing but before we acquire __kvm__.
            if job_id == app.KVM_LANE_CLAIM and not interleaved["done"]:
                interleaved["done"] = True
                other_host = T.instance("i-kvm-concurrent", DOLPHIN, "410", 0, size=app.KVM_SIZE)
                other_host["ClientToken"] = "kvm-concurrent-0"
                ec2.instances.append(other_host)
            return real_claim(repo, job_id, vcpus, production=production, kvm=kvm)

        out = io.StringIO()
        with mock.patch.object(app, "claim", side_effect=interleaving_claim):
            with contextlib.redirect_stdout(out):
                outcome, _ = app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "411", app.KVM_SIZE, [])
        self.assertEqual(outcome, "kvm cap", out.getvalue())
        self.assertEqual(ec2.launched, [], "must not exceed kvm_max=1 when concurrent launch retired its claim")
        self.assertEqual(app.REFUSALS.get("kvm-hosts"), 1)

    def test_tick_keeps_launching_non_kvm_jobs_when_kvm_lane_is_at_cap(self):
        app, ec2 = load_kvm_app(kvm_max="1", org_group=False)
        ec2.instances.append(T.instance("i-kvm-busy", DOLPHIN, "501", 3, size=app.KVM_SIZE))
        ec2.instances[-1]["Tags"].append({"Key": "Vcpus", "Value": "64"})
        app.github.runs[(DOLPHIN, "queued")] = [600]
        app.github.jobs[600] = [
            {"id": 502, "status": "queued", "created_at": "2026-10-12T09:50:00Z", "labels": KVM_LABELS},
            {"id": 503, "status": "queued", "created_at": "2026-10-12T09:51:00Z", "labels": ["self-hosted", "dolphin", "s"]},
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = app.handler({"tick": True}, None)
        self.assertEqual(result["launched"].get("dolphin"), 1, out.getvalue())
        self.assertEqual(result["unlaunched"].get("dolphin", 0), 0, "kvm cap is a cap working, not an unlaunched failure")
        self.assertEqual([kw["InstanceType"] for kw in ec2.launched], ["c7a.2xlarge"])

    def test_kvm_metal_host_gets_15_minute_boot_grace_while_x86_vm_gets_10(self):
        app, ec2 = load_kvm_app(kvm_max="2", org_group=False)
        repos, _ = app.config()
        cfg = repos[DOLPHIN]
        metal = T.instance("i-metal-boot", DOLPHIN, "301", age_min=12, size=app.KVM_SIZE)
        vm = T.instance("i-vm-stuck", DOLPHIN, "302", age_min=12, size="s")
        ec2.instances = [metal, vm]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            kept = app.reap(DOLPHIN, cfg, "PAT", [metal, vm], {}, complete=True)
        self.assertEqual([i["InstanceId"] for i in kept], ["i-metal-boot"])
        self.assertEqual(ec2.terminated, ["i-vm-stuck"])
        # Past 15 minutes, unregistered metal IS reaped.
        metal["LaunchTime"] = T.NOW - timedelta(minutes=16)
        with contextlib.redirect_stdout(io.StringIO()):
            kept2 = app.reap(DOLPHIN, cfg, "PAT", [metal], {}, complete=True)
        self.assertEqual(kept2, [])
        self.assertEqual(ec2.terminated, ["i-vm-stuck", "i-metal-boot"])


class KvmBootstrapTests(unittest.TestCase):
    def run_bootstrap(
        self,
        *,
        labels="kvm,fcvm",
        has_kvm=True,
        nvme_devs=("nvme1n1", "nvme2n1"),
        root_disk="nvme0n1",
        mounted_devs=(),
        free_kib=50 * 1024 * 1024,
        has_cgroup2=True,
        arch="aarch64",
        prebaked_fcvm=False,
        nft_fails="",
        store="{}",
    ):
        with tempfile.TemporaryDirectory(prefix="kvm-bootstrap-") as scratch:
            root = Path(scratch)
            runner, commands, modules, etc = (root / n for n in ("runner", "bin", "modules", "etc"))
            for d in (runner / "bin", commands, modules, etc / "sudoers.d", etc / "apt" / "apt.conf.d",
                      etc / "github-app-runner", etc / "udev" / "rules.d", etc / "systemd" / "system"):
                d.mkdir(parents=True)
            (runner / ".runner-version").write_text("2.338.2\n")
            (modules / "boto3.py").write_text(
                'import io, json, os, time\nfrom pathlib import Path\n'
                'class SSM:\n'
                '  def get_parameter(self, Name, WithDecryption):\n'
                '    with Path(os.environ["JOURNAL"]).open("a") as f: f.write("read broker\\n")\n'
                '    return {"Parameter": {"Value": "fixture-token"}}\n'
                '  def delete_parameter(self, Name):\n'
                '    with Path(os.environ["JOURNAL"]).open("a") as f: f.write("delete broker\\n")\n'
                'class NoSuchKey(Exception): pass\n'
                'class Store:\n'
                '  exceptions = type("E", (), {"NoSuchKey": NoSuchKey})\n'
                '  objects = json.loads(os.environ["STORE"])\n'
                '  def list_objects_v2(self, Bucket, Prefix, Delimiter):\n'
                '    with Path(os.environ["JOURNAL"]).open("a") as f: f.write(f"list {Bucket}/{Prefix}\\n")\n'
                '    if "hangs" in self.objects: time.sleep(60)\n'
                '    if "refuses" in self.objects: raise ConnectionError("https://store.example/?X-Amz-Signature=secret")\n'
                '    return {"CommonPrefixes": [{"Prefix": p} for p in sorted({"/".join(k.split("/")[:2]) + "/" for k in self.objects})]}\n'
                '  def get_object(self, Bucket, Key):\n'
                '    if Key not in self.objects: raise NoSuchKey()\n'
                '    return {"Body": io.BytesIO(self.objects[Key].encode())}\n'
                '  def generate_presigned_url(self, call, Params, ExpiresIn):\n'
                '    return f"https://{Params[\'Bucket\']}.example/{Params[\'Key\']}?{call}&expires={ExpiresIn}&X-Amz-Signature=secret"\n'
                'def client(svc, region_name=None, config=None):\n'
                '  if svc != "s3": return SSM()\n'
                '  assert region_name == "us-east-2", region_name\n'
                '  return Store()\n'
            )
            (modules / "botocore").mkdir()
            (modules / "botocore" / "config.py").write_text("def Config(**settings): return settings\n")
            (modules / "botocore" / "exceptions.py").touch()

            kvm_dev = root / "dev" / "kvm"
            kvm_dev.parent.mkdir(parents=True)
            if has_kvm:
                kvm_dev.write_text("")
                kvm_dev.chmod(0o600)
            uffd_dev = root / "dev" / "userfaultfd"
            uffd_dev.write_text("")
            uffd_dev.chmod(0o600)
            proc_sys = root / "proc" / "sys"
            for rel in (
                "kernel/apparmor_restrict_unprivileged_userns",
                "kernel/unprivileged_userns_clone",
                "vm/unprivileged_userfaultfd",
                "net/ipv4/conf/all/forwarding",
                "net/ipv4/ping_group_range",
            ):
                p = proc_sys / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("0\n")

            cgroup_root = root / "sys" / "fs" / "cgroup"
            cgroup_root.mkdir(parents=True)
            slice_dir = cgroup_root / "dolphin-ci.slice"
            if has_cgroup2:
                (cgroup_root / "cgroup.controllers").write_text("cpu io memory pids\n")
                (cgroup_root / "cgroup.subtree_control").write_text("cpu memory\n")
                slice_dir.mkdir(parents=True)
                (slice_dir / "cgroup.controllers").write_text("cpu io memory\n")
                (slice_dir / "cgroup.subtree_control").write_text("")
                (slice_dir / "cgroup.procs").write_text("")

            btrfs_mount = root / "mnt" / "btrfs"
            tmpfs_dir = root / "mnt" / "fcvm-tmpfs"
            opt_fcvm = root / "opt" / "fcvm"
            fcvm_bin = root / "usr" / "local" / "bin" / "fcvm"
            fcvm_cfg = etc / "fcvm" / "rootfs-config.toml"
            prebaked_assets = opt_fcvm / "assets"
            if prebaked_fcvm:
                fcvm_bin.parent.mkdir(parents=True, exist_ok=True)
                fcvm_bin.write_text(
                    '#!/bin/bash\nset -euo pipefail\n'
                    'echo "fcvm FCVM_DATA_DIR=${FCVM_DATA_DIR:-} $*" >> "$JOURNAL"\n'
                )
                fcvm_bin.chmod(0o755)
                fcvm_cfg.parent.mkdir(parents=True, exist_ok=True)
                fcvm_cfg.write_text('[paths]\nassets_dir = "/mnt/btrfs/fcvm-assets"\ndata_dir = "/mnt/btrfs/fcvm-scratch"\n')
                (prebaked_assets / "initrd").mkdir(parents=True, exist_ok=True)
                (prebaked_assets / "initrd" / "fc-agent.img").write_text("prebaked-initrd\n")
                (opt_fcvm / ".fcvm-install-stamp").write_text("a93d45520041ea665c1c5a85c1670c04cf2c1e4b bsha asha\n")
            journal = root / "journal"
            journal.touch()
            (root / "bootstrap.log").touch()

            nvme_lines = "nvme0n1 disk Amazon Elastic Block Store\nnvme3n1 disk Amazon Elastic Block Store\n"
            nvme_lines += "".join(f"{dev} disk Amazon EC2 NVMe Instance Storage\n" for dev in nvme_devs)
            stub = root / "stub"
            stub.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
cmd = Path(sys.argv[0]).name
args = sys.argv[1:]
journal = Path(os.environ["JOURNAL"])
def rec(msg):
    with journal.open("a") as f:
        f.write(msg + "\\n")
if cmd == "uname":
    print({arch!r})
elif cmd == "curl":
    if args[-1].endswith("/meta-data/instance-id"):
        print("i-0123456789abcdef0")
    else:
        print("imds-token")
elif cmd == "dpkg-query":
    print("install ok installed")
elif cmd == "id":
    print("1001")
elif cmd == "getent":
    sys.exit(0)
elif cmd in ("groupadd", "sync", "chgrp", "chown", "sysctl", "apt-get", "useradd", "tar", "umount"):
    rec(f"{{cmd}} {{' '.join(args)}}")
elif cmd == "nft":
    if os.environ.get("NFT_FAILS"):
        sys.exit(1)
    rec("nft " + sys.stdin.read().replace(chr(10), " "))
elif cmd == "usermod":
    rec(f"usermod {{' '.join(args)}}")
elif cmd == "chmod":
    rec(f"chmod {{' '.join(args)}}")
    os.chmod(args[1], int(args[0], 8))
elif cmd == "systemctl":
    rec(f"systemctl {{' '.join(args)}}")
elif cmd == "findmnt":
    if args[-1] == "/":
        print("/dev/nvme0n1p1")
    else:
        print("")
elif cmd == "lsblk":
    if "PKNAME" in args:
        print({root_disk!r})
    elif args == ["-dn", "-o", "NAME,TYPE,MODEL"]:
        sys.stdout.write({nvme_lines!r})
    else:
        sys.exit(1)
elif cmd == "mountpoint":
    sys.exit(0 if {bool(mounted_devs)!r} else 1)
elif cmd == "btrfs":
    for idx, device in enumerate({mounted_devs!r}, start=1):
        print(f"devid {{idx}} size 800 used 15 path /dev/{{device}}")
elif cmd == "mkfs.btrfs":
    rec(f"mkfs.btrfs {{' '.join(args)}}")
elif cmd == "mount":
    rec(f"mount {{' '.join(args)}}")
elif cmd == "df":
    print("Filesystem 1024-blocks Used Available Capacity Mounted on")
    print(f"/dev/nvme1n1 {free_kib * 2} 1024 {free_kib} 1% {{args[-1]}}")
elif cmd == "install":
    Path(args[-1]).mkdir(parents=True, exist_ok=True)
elif cmd == "shutdown":
    rec("shutdown")
elif cmd == "sudo":
    os.execvp(args[3], args[3:])
elif cmd == "config.sh":
    assert os.environ.pop("ACTIONS_RUNNER_INPUT_TOKEN") == "fixture-token"
    Path(".env").touch()
    Path(".path").write_text("/usr/bin:/bin\\n")
    rec(f"config.sh {{' '.join(args)}}")
elif cmd == "run.sh":
    rec("run.sh")
else:
    raise AssertionError(f"unexpected stub command {{cmd}} {{args}}")
""")
            stub.chmod(0o755)
            for name in (
                "uname", "curl", "dpkg-query", "id", "getent", "groupadd", "usermod", "chgrp", "chmod",
                "chown", "sysctl", "systemctl", "findmnt", "lsblk", "mountpoint", "mkfs.btrfs", "mount",
                "umount", "btrfs", "df", "install", "sudo", "sync", "shutdown", "apt-get", "useradd", "tar", "nft",
            ):
                (commands / name).symlink_to(stub)
            for name in ("config.sh", "run.sh"):
                (runner / name).symlink_to(stub)

            script = BOOTSTRAP.read_text()
            for before, after in {
                "/var/log/github-app-runner.log": root / "bootstrap.log",
                "/etc/": f"{etc}/",
                "/home/runner/actions-runner": runner,
                "/home/runner/work": root / "work",
                "/opt/hostedtoolcache": root / "toolcache",
            }.items():
                script = script.replace(before, str(after))
            script = (
                script.replace("@@VM_SNAPSHOT_URLS@@", SNAPSHOT_URLS.read_text())
                .replace("@@CI_STORE@@", "example-store")
                .replace("timeout -k 2 20 ", "timeout -k 2 2 ")
                .replace("@@REPO@@", DOLPHIN)
                .replace("@@LABELS@@", labels)
                .replace("@@REGISTRATION@@", "repository")
            )
            env = {
                "PATH": f"{commands}:/usr/bin:/bin",
                "PYTHONPATH": str(modules),
                "PYTHONDONTWRITEBYTECODE": "1",
                "JOURNAL": str(journal),
                "FCVM_KVM_DEVICE": str(kvm_dev),
                "FCVM_USERFAULTFD_DEVICE": str(uffd_dev),
                "FCVM_UDEV_RULES_DIR": str(etc / "udev" / "rules.d"),
                "FCVM_SYSCTL_D_DIR": str(etc / "sysctl.d"),
                "FCVM_PROC_SYS": str(proc_sys),
                "FCVM_CGROUP_ROOT": str(cgroup_root),
                "FCVM_SYSTEMD_UNIT_DIR": str(etc / "systemd" / "system"),
                "FCVM_BTRFS_MOUNT": str(btrfs_mount),
                "FCVM_SCRATCH_DIR": str(btrfs_mount / "fcvm-scratch"),
                "FCVM_TMPFS_DIR": str(tmpfs_dir),
                "FCVM_BIN": str(fcvm_bin),
                "FCVM_KERNEL_PATH": str(opt_fcvm / "vmlinux"),
                "FCVM_CONFIG_PATH": str(fcvm_cfg),
                "FCVM_PREBAKED_ASSETS_DIR": str(prebaked_assets),
                "NFT_FAILS": nft_fails,
                "STORE": store,
                "FCVM_SNAPSHOT_URLS_DIR": str(root / "snapshot-urls"),
                "FCVM_SNAPSHOT_READER": pwd.getpwuid(os.getuid()).pw_name,
            }
            res = subprocess.run(["bash", "-s"], input=script, text=True, capture_output=True, timeout=15, env=env)
            urls = {p.name: (oct(p.stat().st_mode & 0o777), json.loads(p.read_text())) for p in (root / "snapshot-urls").glob("*")}
            log = res.stdout + res.stderr + (root / "bootstrap.log").read_text()
            env_file = (runner / ".env").read_text() if (runner / ".env").exists() else ""
            slice_unit = (etc / "systemd" / "system" / "dolphin-ci.slice").read_text() if (etc / "systemd" / "system" / "dolphin-ci.slice").exists() else ""
            udev_rule = (etc / "udev" / "rules.d" / "99-dolphin-kvm.rules").read_text() if (etc / "udev" / "rules.d" / "99-dolphin-kvm.rules").exists() else ""
            uffd_rule = (etc / "udev" / "rules.d" / "99-fcvm-userfaultfd.rules").read_text() if (etc / "udev" / "rules.d" / "99-fcvm-userfaultfd.rules").exists() else ""
            sysctl_conf = (etc / "sysctl.d" / "99-fcvm.conf").read_text() if (etc / "sysctl.d" / "99-fcvm.conf").exists() else ""
            setup_stamp = (btrfs_mount / "fcvm-assets" / ".fcvm-setup-commit").read_text() if (btrfs_mount / "fcvm-assets" / ".fcvm-setup-commit").exists() else ""
            hydrated_initrd = (btrfs_mount / "fcvm-assets" / "initrd" / "fc-agent.img").exists()
            subtree = (slice_dir / "cgroup.subtree_control").read_text() if (slice_dir / "cgroup.subtree_control").exists() else ""
            return res.returncode, journal.read_text().splitlines(), log, env_file, slice_unit, udev_rule, subtree, {
                "uffd_rule": uffd_rule,
                "sysctl_conf": sysctl_conf,
                "setup_stamp": setup_stamp,
                "hydrated_initrd": hydrated_initrd,
                "uffd_mode": oct(uffd_dev.stat().st_mode & 0o777),
                "snapshot_urls": urls,
            }

    def test_bootstrap_syntax_and_arm64_runner_sha_pin_match_autoscale(self):
        subprocess.run(["bash", "-n", str(BOOTSTRAP)], check=True)
        text = BOOTSTRAP.read_text()
        autoscale = (ROOT / "runner-autoscale.tf").read_text()
        arm64_sha = re.search(r'arm64\)\s*RUNNER_SHA256="([0-9a-f]{64})"', autoscale).group(1)
        self.assertIn(f"RUNNER_SHA256='{arm64_sha}'", text)
        self.assertIn("actions-runner-linux-${RUNNER_ARCH:-x64}-$RUNNER_VERSION.tar.gz", text)

    def test_kvm_bootstrap_configures_kvm_btrfs_tmpfs_cgroup_v2_and_exports_fcvm_paths(self):
        code, journal, log, env_file, slice_unit, udev_rule, subtree, extra = self.run_bootstrap()
        self.assertEqual(code, 0, log)
        self.assertIn("usermod -aG kvm runner", journal)
        self.assertEqual([line for line in journal if line.startswith("mkfs.btrfs")],
                         ["mkfs.btrfs -d raid0 -m raid0 /dev/nvme1n1 /dev/nvme2n1"])
        self.assertTrue(any("user_subvol_rm_allowed" in line and "/mnt/btrfs" in line for line in journal), journal)
        self.assertTrue(any(line.startswith("mount -t tmpfs -o size=32G,mode=0755,uid=1001,gid=1001 tmpfs") for line in journal), journal)
        self.assertIn('KERNEL=="kvm", GROUP="kvm", MODE="0660"', udev_rule)
        self.assertEqual(extra["uffd_rule"], 'KERNEL=="userfaultfd", MODE="0666"\n')
        self.assertEqual(extra["uffd_mode"], "0o666")
        for line in (
            "kernel.apparmor_restrict_unprivileged_userns = 0",
            "kernel.unprivileged_userns_clone = 1",
            "vm.unprivileged_userfaultfd = 1",
            "net.ipv4.conf.all.forwarding = 1",
            "net.ipv4.ping_group_range = 0 2147483647",
        ):
            self.assertIn(line, extra["sysctl_conf"])
        self.assertIn("sysctl -w kernel.apparmor_restrict_unprivileged_userns=0", journal)
        self.assertIn("CPUAccounting=yes", slice_unit)
        self.assertIn("MemoryAccounting=yes", slice_unit)
        self.assertIn("IOAccounting=yes", slice_unit)
        for ctrl in ("cpu", "memory", "io"):
            self.assertIn(ctrl, subtree)
        self.assertIn("FCVM_BIN=", env_file)
        self.assertIn("FCVM_KERNEL_PATH=", env_file)
        self.assertIn("FCVM_DATA_DIR=", env_file)
        self.assertIn("FCVM_SCRATCH_DIR=", env_file)
        self.assertIn("FCVM_TMPFS_DIR=", env_file)
        self.assertIn("DOLPHIN_CGROUP_SLICE=", env_file)
        # KVM setup happened before reading the broker credential.
        self.assertLess(journal.index("usermod -aG kvm runner"), journal.index("read broker"))
        self.assertIn("run.sh", journal)

    def test_kvm_bootstrap_hydrates_prebaked_assets_and_completes_fcvm_setup_before_registering(self):
        code, journal, log, env_file, _, _, _, extra = self.run_bootstrap(prebaked_fcvm=True)
        self.assertEqual(code, 0, log)
        self.assertTrue(extra["hydrated_initrd"])
        self.assertEqual(extra["setup_stamp"], "a93d45520041ea665c1c5a85c1670c04cf2c1e4b\n")
        runtime_idx = next(i for i, line in enumerate(journal) if "setup --runtime-dir --config" in line)
        setup_idx = next(i for i, line in enumerate(journal) if line.startswith("fcvm FCVM_DATA_DIR=") and "setup --config" in line)
        self.assertLess(runtime_idx, setup_idx)
        self.assertLess(setup_idx, journal.index("read broker"))
        self.assertIn("FCVM_DATA_DIR=", env_file)

    def test_kvm_bootstrap_fails_closed_before_registration_when_prerequisites_missing(self):
        for name, kwargs, needle in (
            ("missing_kvm", {"has_kvm": False}, "/kvm missing"),
            ("unknown_root", {"root_disk": ""}, "cannot identify root disk"),
            ("mounted_ebs", {"mounted_devs": ("nvme1n1", "nvme3n1")}, "unexpected devices mounted"),
            ("no_nvme", {"nvme_devs": ()}, "no instance-store NVMe"),
            ("low_disk", {"free_kib": 10 * 1024 * 1024}, "KiB free"),
            ("no_cgroup2", {"has_cgroup2": False}, "unified cgroup v2"),
        ):
            with self.subTest(case=name):
                code, journal, log, *_ = self.run_bootstrap(**kwargs)
                self.assertNotEqual(code, 0, log)
                self.assertIn(needle, log)
                self.assertNotIn("read broker", journal, "must refuse before reading bootstrap credential")
                if name in ("mounted_ebs", "unknown_root", "no_nvme"):
                    self.assertFalse(any(line.startswith("mkfs.btrfs") for line in journal))
                self.assertNotIn("run.sh", journal)
                self.assertEqual(journal[-1], "shutdown")

    def test_non_kvm_bootstrap_skips_all_kvm_setup(self):
        code, journal, log, env_file, slice_unit, udev_rule, _, extra = self.run_bootstrap(
            labels="dolphin,l", has_kvm=False, nvme_devs=(), has_cgroup2=False, arch="x86_64",
        )
        self.assertEqual(code, 0, log)
        self.assertEqual(slice_unit, "")
        self.assertEqual(udev_rule, "")
        self.assertEqual(extra["sysctl_conf"], "")
        self.assertNotIn("FCVM_BIN=", env_file)
        self.assertNotIn("FCVM_DATA_DIR=", env_file)
        self.assertFalse(any("mkfs.btrfs" in line or "usermod" in line for line in journal), journal)


    def test_nested_host_refuses_the_runner_user_the_metadata_service_before_it_registers(self):
        code, journal, log, env_file, *_ = self.run_bootstrap(labels="dolphin,nested", arch="x86_64")
        self.assertEqual(code, 0, log)
        rule = next(i for i, line in enumerate(journal) if line.startswith("nft "))
        self.assertIn("meta skuid != 0 ip daddr 169.254.169.254 reject", journal[rule])
        self.assertIn("meta skuid != 0 ip6 daddr fd00:ec2::254 reject", journal[rule])
        self.assertLess(rule, journal.index("read broker"))
        self.assertIn("usermod -aG kvm runner", journal)
        self.assertIn("FCVM_DATA_DIR=", env_file)
        code, journal, log, *_ = self.run_bootstrap(labels="dolphin,nested", arch="x86_64", nft_fails="1")
        self.assertNotEqual(code, 0, log)
        self.assertNotIn("read broker", journal)

    def test_the_bare_metal_and_ordinary_hosts_set_no_metadata_rule(self):
        for kwargs in ({}, {"labels": "dolphin,l", "has_kvm": False, "arch": "x86_64"}):
            code, journal, log, *_ = self.run_bootstrap(**kwargs)
            self.assertEqual(code, 0, log)
            self.assertFalse(any(line.startswith("nft ") for line in journal), journal)

    POINTER = {"manifest": "vm/pipeline/k1/manifest", "data": "vm/pipeline/k1/data"}

    def test_nested_host_leaves_its_jobs_addresses_of_each_snapshot_before_it_registers(self):
        code, journal, log, env_file, *_, extra = self.run_bootstrap(labels="dolphin,nested", arch="x86_64", store=json.dumps({
            "vm/pipeline/latest.json": json.dumps({**self.POINTER, "made": "2027-01-01"}),
            "vm/unfinished/k1/data": "",                                                    # no pointer
            "vm/broken/latest.json": "{",
            "vm/elsewhere/latest.json": json.dumps(self.POINTER),                           # another suite's objects
        }))
        self.assertEqual(code, 0, log)
        life = int(re.search(r'MAX_LIFETIME_MINUTES = "(\d+)"', APP_TF.read_text()).group(1)) * 60
        url = "https://example-store.example/vm/pipeline/k1/{}?get_object&expires=%d&X-Amz-Signature=secret" % life
        self.assertEqual(extra["snapshot_urls"], {
            "pipeline.json": ("0o400", {"manifest": url.format("manifest"), "data": url.format("data")}),
        }, "fcvm's own form, for the jobs' user alone, for as long as a host may live; and nothing else in the directory")
        self.assertLess(journal.index("list example-store/vm/"), journal.index("read broker"))
        self.assertRegex(env_file, r"(?m)^FCVM_SNAPSHOT_URLS_DIR=.*/snapshot-urls$")
        self.assertIn("VM snapshots for: pipeline\n", log)
        self.assertIn("no VM snapshot for broken (JSONDecodeError)", log)
        self.assertIn("no VM snapshot for elsewhere (ValueError)", log)
        self.assertNotIn("Signature", log)

    def test_nested_host_registers_without_snapshots_when_the_store_has_none_or_does_not_answer(self):
        for store, line in (("{}", "VM snapshots for: no suite"), ('{"refuses": ""}', "did not answer (ConnectionError)"),
                            ('{"hangs": ""}', "no VM snapshots: reading the CI store failed or took over")):
            with self.subTest(store=store):
                code, journal, log, *_, extra = self.run_bootstrap(labels="dolphin,nested", arch="x86_64", store=store)
                self.assertEqual(code, 0, log)
                self.assertEqual(extra["snapshot_urls"], {})
                self.assertEqual(sum("VM snapshots" in entry for entry in log.splitlines()), 1, log)
                self.assertIn(line, log)
                self.assertNotIn("Signature", log)
                self.assertIn("run.sh", journal)

    def test_no_other_host_reads_the_store(self):
        for kwargs in ({}, {"labels": "dolphin,l", "has_kvm": False, "arch": "x86_64"}):
            code, journal, log, env_file, *_, extra = self.run_bootstrap(store='{"refuses": ""}', **kwargs)
            self.assertEqual(code, 0, log)
            self.assertFalse(any(entry.startswith("list ") for entry in journal), journal)
            self.assertNotIn("FCVM_SNAPSHOT_URLS_DIR", env_file)

    def test_a_launch_carries_the_program_and_terraform_gives_it_the_stores_name(self):
        app, _ = load_kvm_app()
        script = app.user_data(DOLPHIN, "dolphin,nested", jit=True)
        self.assertIn(SNAPSHOT_URLS.read_text().rstrip(), script)
        self.assertNotIn("@@VM_SNAPSHOT_URLS@@", script)
        archive = re.search(r'data "archive_file" "runner_app" \{.*?\n\}', APP_TF.read_text(), re.S).group()
        self.assertIn('runner-app/bootstrap.sh"), "@@CI_STORE@@", aws_s3_bucket.dolphin_labs_ci_store.bucket)', archive)
        self.assertIn('filename = "vm_snapshot_urls.py"', archive)


class NestedLaneTests(KvmEnvCleanup):
    LABELS = ["self-hosted", "dolphin", "nested"]

    def tearDown(self):
        os.environ.pop("DOLPHIN_NESTED_MAX", None)
        super().tearDown()

    def load(self, cap, **kw):
        loaded = load_kvm_app(kvm_max="0", **kw)
        os.environ["DOLPHIN_NESTED_MAX"] = cap
        return loaded

    def test_off_by_default_and_never_another_repos(self):
        app = self.load("0")[0]
        repos, _ = app.config()
        self.assertIsNone(app.job_size(repos[DOLPHIN], self.LABELS))
        os.environ["DOLPHIN_NESTED_MAX"] = "1"
        repos, _ = app.config()
        self.assertEqual(app.job_size(repos[DOLPHIN], self.LABELS), "nested")
        for other in (FILMS, IMAGINE, COLTON):
            self.assertNotIn("nested", repos[other]["sizes"], other)
        os.environ["DOLPHIN_NESTED_MAX"] = "5"
        with self.assertRaises(RuntimeError):
            app.config()

    def test_only_a_nested_launch_sets_the_cpu_option_and_stays_in_ohio_under_its_cap(self):
        app, ec2s, *_ = self.load("1", regions=True)
        repos, networks = app.config()
        cfg = repos[DOLPHIN]
        with mock.patch.object(app, "org_pool_token", return_value="ORG"), \
                mock.patch.object(app, "org_jit_config", return_value=("JIT", app.now() + app.BOOT_GRACE)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            first, _ = app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "1", "nested", [])
            second, _ = app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "2", "nested", [])
            plain, _ = app.ensure_runner(DOLPHIN, cfg, networks, "PAT", "3", "l", [])
        self.assertEqual((first, second, plain), ("launched", "nested cap", "launched"), out.getvalue())
        nested, ordinary = ec2s[R.OHIO].launched
        self.assertEqual(nested["CpuOptions"], {"NestedVirtualization": "enabled"})
        self.assertEqual(nested["InstanceType"], "c8id.8xlarge")
        self.assertNotIn("CpuOptions", ordinary)
        R.refuse_all(ec2s[R.OHIO])
        os.environ["DOLPHIN_NESTED_MAX"] = "4"
        repos, networks = app.config()
        with mock.patch.object(app, "org_pool_token", return_value="ORG"), contextlib.redirect_stdout(io.StringIO()):
            app.ensure_runner(DOLPHIN, repos[DOLPHIN], networks, "PAT", "4", "nested", [])
        self.assertEqual(ec2s[R.WEST].launched, [], "a region outside NESTED_REGIONS is never asked")

    def test_nested_image_only_in_west_still_launches_in_ohio_from_canonical(self):
        app, ec2s, *_ = self.load("1", regions=True)
        repos, networks = app.config()
        ec2s[R.WEST].images = [T.ami("ami-west-nested", "2027-01-01T00:00:00Z", name=app.NESTED_IMAGE, repo=DOLPHIN)]
        ec2s[R.OHIO].images = []
        with mock.patch.object(app, "org_pool_token", return_value="ORG"),                 mock.patch.object(app, "org_jit_config", return_value=("JIT", app.now() + app.KVM_BOOT_GRACE)),                 contextlib.redirect_stdout(io.StringIO()) as out:
            outcome, _ = app.ensure_runner(DOLPHIN, repos[DOLPHIN], networks, "PAT", "9", "nested", [])
        self.assertEqual(outcome, "launched", out.getvalue())
        self.assertEqual(len(ec2s[R.OHIO].launched), 1)
        self.assertEqual(ec2s[R.WEST].launched, [])

    def test_nested_jit_expiry_uses_fifteen_minute_boot_grace_and_nested_cap_holds_cursor_and_tick(self):
        app, *_ = self.load("1", regions=True)
        repos, _ = app.config()
        cfg = repos[DOLPHIN]
        t0 = app.now()
        with mock.patch.object(app, "now", return_value=t0),                 mock.patch.object(app, "github", return_value={"encoded_jit_config": "QUJDRA==", "runner": {"name": "i-1"}}):
            _, exp_nested = app.org_jit_config(cfg, "ORG", "i-1", "nested")
            _, exp_plain = app.org_jit_config(cfg, "ORG", "i-1", "l")
        self.assertEqual(exp_nested - t0, app.KVM_BOOT_GRACE)
        self.assertEqual(exp_plain - t0, app.BOOT_GRACE)
        self.assertIn("nested cap", app.TICK_AT_LIMIT)
        k1, k2 = ("2027-01-01T00:01:00Z", 10), ("2027-01-01T00:02:00Z", 11)
        scanned = {"read": {}, "done": {"queued": [k1, k2]}, "ended": {"queued": False},
                   "runs": {"99": ("queued", k2)}, "ages": {"99": 30.0}}
        saved = []
        with mock.patch.object(app, "save_scan_cursor", side_effect=lambda _r, c: saved.append(c)),                 mock.patch.object(app, "save_waiting"):
            app.record_scan(DOLPHIN, cfg, scanned, [("99", "nested")], {"99": "nested cap"}, [], set(), {})
        self.assertEqual(saved, [{"queued": k1}])

    def test_reap_keeps_offline_nested_jit_record_within_boot_grace_and_reaps_after(self):
        app, ec2s, *_ = self.load("1", regions=True)
        repos, _ = app.config()
        cfg = repos[DOLPHIN]
        t0 = app.now()
        def inst(iid, mins):
            return {"InstanceId": iid, "LaunchTime": t0 - app.timedelta(minutes=mins),
                    "State": {"Name": "running"},
                    "Tags": [{"Key": "Repo", "Value": DOLPHIN}, {"Key": "Size", "Value": "nested"}]}
        live = [inst("i-booting", 12), inst("i-online-idle", 12), inst("i-expired", 16)]
        ec2s[R.OHIO].instances = list(live)
        runners = {
            "i-booting": {"id": 1, "name": "i-booting", "status": "offline", "busy": False},
            "i-online-idle": {"id": 2, "name": "i-online-idle", "status": "online", "busy": False},
            "i-expired": {"id": 3, "name": "i-expired", "status": "offline", "busy": False},
        }
        with mock.patch.object(app, "now", return_value=t0),                 mock.patch.object(app, "github", return_value={}),                 contextlib.redirect_stdout(io.StringIO()):
            kept = app.reap(DOLPHIN, cfg, "PAT", live, runners, complete=True)
        self.assertEqual([i["InstanceId"] for i in kept], ["i-booting"])
        self.assertEqual(set(ec2s[R.OHIO].terminated + ec2s[R.WEST].terminated), {"i-online-idle", "i-expired"})


class KvmTerraformTests(unittest.TestCase):
    TF = APP_TF.read_text()

    def test_kvm_variable_env_iam_and_alarm_are_bounded_and_isolated_from_fcvm_pat(self):
        self.assertRegex(self.TF, r'variable "dolphin_fcvm_kvm_max_runners"')
        self.assertIn("DOLPHIN_KVM_MAX", self.TF)
        # Never touches /github-runner/pat or fcvm's Purpose=github-runner AMI.
        self.assertNotIn("/github-runner/pat", self.TF)
        policy = re.search(r'resource "aws_iam_role_policy" "runner_app_lambda" \{.*?\n\}', self.TF, re.S).group()
        self.assertIn("ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id", policy)
        self.assertIn("ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id", policy)
        alarm = re.search(r'resource "aws_cloudwatch_metric_alarm" "too_many_app_kvm_runners" \{.*?\n\}', self.TF, re.S)
        self.assertIsNotNone(alarm)
        self.assertIn('metric_name         = "LiveKvmRunners"', alarm.group())
        self.assertIn('threshold           = var.dolphin_fcvm_kvm_max_runners', alarm.group())
        self.assertIn("dolphin-labs-hq/dolphin-labs", REPOS_TF.read_text())
        self.assertIn("KVM", REPOS_TF.read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
