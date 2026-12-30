#!/usr/bin/env python3
"""The app runners launch in Ohio first and fall back to us-west-1 (runner-app.tf, local.runner_app_regions).

Runs the real runner-app/app_runner.py against one fake EC2 per region (the fakes of scripts/test-app-runner.py), and
checks the Terraform that carries the region list into the controller's environment and its IAM: the launch order and
the walk from region to region, reads that fail closed in any region, writes about an instance in the region that owns
it, the control plane (SSM, DynamoDB, Secrets Manager, CloudWatch) in us-west-1 whatever the region, and grants on
exactly the listed regions' resources. Nothing here touches AWS or GitHub.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "runner-app" / "app_runner.py"
APP_TF = (ROOT / "runner-app.tf").read_text()
VPC_TF = (ROOT / "runner-vpc.tf").read_text()
PBOX_TF = (ROOT / "ohio-pbox.tf").read_text()
BOOTSTRAP = (ROOT / "runner-app" / "bootstrap.sh").read_text()

_spec = importlib.util.spec_from_file_location("test_app_runner_helpers", ROOT / "scripts" / "test-app-runner.py")
T = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(T)

OHIO, WEST = "us-east-2", "us-west-1"
NETWORKS = [
    {"region": OHIO, "security_group_id": "sg-ohio", "subnets": [["subnet-2a", "us-east-2a"], ["subnet-2b", "us-east-2b"]]},
    {"region": WEST, "security_group_id": "sg-west", "subnets": [["subnet-c", "us-west-1c"], ["subnet-a", "us-west-1a"]]},
]


class RegionSSM(T.FakeSSM):
    """Canonical's parameter names a different AMI in each region."""
    def __init__(self, region):
        super().__init__()
        self.region = region

    def get_parameter(self, Name, WithDecryption=False):
        assert Name.startswith("/aws/service/canonical/"), Name
        return {"Parameter": {"Value": f"ami-canonical-{self.region}"}}


def load(networks=NETWORKS):
    """The controller with LAUNCH_NETWORKS set, every boto3 client recorded with its region, and one fake EC2 per
    region. Returns (module, {region: FakeEC2}, control SSM, {region: SSM}, created clients)."""
    ec2s = {n["region"]: T.FakeEC2() for n in networks}
    ssms = {n["region"]: RegionSSM(n["region"]) for n in networks}
    dynamo, cw = T.FakeDynamo(), T.FakeCloudWatch()
    secrets = T.FakeSecrets({f"github-runner/repo-pat/{repo}": f"PAT-{n}" for n, repo in enumerate(T.REPOS)})
    made = []

    def client(name, region_name=None, config=None):
        made.append((name, region_name))
        if name == "ec2":
            return T.Hooked(ec2s[region_name])
        if name == "ssm":
            return T.Hooked(ssms[region_name])
        return T.Hooked({"secretsmanager": secrets, "dynamodb": dynamo, "cloudwatch": cw, "lambda": T.FakeLambda()}[name])

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = client
    sys.modules["boto3"] = fake_boto3
    fake_botocore, fake_config = types.ModuleType("botocore"), types.ModuleType("botocore.config")
    fake_config.Config = lambda **kw: types.SimpleNamespace(**kw)
    fake_botocore.config = fake_config
    sys.modules["botocore"], sys.modules["botocore.config"] = fake_botocore, fake_config
    env = dict(T.ENV, LAUNCH_NETWORKS=json.dumps(networks))
    with mock.patch.dict(os.environ, env):
        spec = importlib.util.spec_from_file_location("app_runner_regions_under_test", APP)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    # The module reads LAUNCH_NETWORKS again at config(); keep it set for the test's lifetime.
    os.environ["LAUNCH_NETWORKS"] = json.dumps(networks)
    mod.github = T.FakeGitHub()
    mod.now = lambda: T.NOW
    mod.fake_dynamo, mod.fake_cloudwatch = dynamo, cw
    control = ssms.get(WEST)
    return mod, ec2s, control, ssms, made


def refuse_all(ec2, code="InsufficientInstanceCapacity"):
    real = ec2.run_instances

    def run_instances(**kw):
        ec2.attempts = getattr(ec2, "attempts", []) + [kw]
        raise T.Refused(code)
    ec2.run_instances = run_instances
    return real


def launch(mod, repo=T.COLTON, cfg=None, job="7", size="xl"):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        outcome, _ = mod.ensure_runner(repo, cfg or T.REPOS[repo], mod.config()[1], "PAT", job, size, [])
    return outcome, out.getvalue()


class Base(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("LAUNCH_NETWORKS", None)


class LaunchOrderTests(Base):
    def test_ohio_is_tried_first_with_its_own_subnet_security_group_and_image(self):
        mod, ec2, control, _, _ = load()
        outcome, _ = launch(mod)
        self.assertEqual(outcome, "launched")
        (kw,) = ec2[OHIO].launched
        self.assertEqual(ec2[WEST].launched, [])
        self.assertEqual(kw["NetworkInterfaces"][0]["SubnetId"], "subnet-2a")
        self.assertEqual(kw["NetworkInterfaces"][0]["Groups"], ["sg-ohio"])
        self.assertEqual(kw["ImageId"], f"ami-canonical-{OHIO}", "Canonical's image of the region it launches in")

    def test_every_ohio_pool_before_any_us_west_1_pool(self):
        mod, ec2, *_ = load()
        refuse_all(ec2[OHIO])
        outcome, log = launch(mod)
        self.assertEqual(outcome, "launched")
        tried = [(kw["InstanceType"], kw["NetworkInterfaces"][0]["SubnetId"]) for kw in ec2[OHIO].attempts]
        self.assertEqual(tried, [(t, s) for t in T.SIZES["xl"] for s in ("subnet-2a", "subnet-2b")],
                         "a type in every zone before the next type")
        (kw,) = ec2[WEST].launched
        self.assertEqual((kw["NetworkInterfaces"][0]["SubnetId"], kw["NetworkInterfaces"][0]["Groups"]), ("subnet-c", ["sg-west"]))
        self.assertEqual(kw["ImageId"], f"ami-canonical-{WEST}")
        self.assertIn(f"trying {WEST}", log)

    def test_a_pool_that_just_refused_goes_behind_the_other_regions_pools(self):
        mod, ec2, *_ = load()
        refuse_all(ec2[OHIO])
        launch(mod, job="7")
        ec2[OHIO].attempts = []
        launch(mod, job="8")
        self.assertEqual(getattr(ec2[OHIO], "attempts", []), [], "the next launch starts in us-west-1, not at Ohio's refused pools")
        self.assertEqual(len(ec2[WEST].launched), 2)

    def test_ohios_spot_quota_sends_the_launch_on_after_one_call_and_is_not_the_alarmed_refusal(self):
        mod, ec2, *_ = load()
        refuse_all(ec2[OHIO], "MaxSpotInstanceCountExceeded")
        outcome, log = launch(mod)
        self.assertEqual(outcome, "launched")
        self.assertEqual(len(ec2[OHIO].attempts), 1, "a quota holds for the whole region: one call, then the next region")
        self.assertEqual(len(ec2[WEST].launched), 1)
        self.assertEqual(mod.REFUSALS, {"fallback-spot-quota": 1}, "spot-quota (alarmed) is for a job that waits")

    def test_the_last_regions_quota_is_raised_and_counted_as_before(self):
        mod, ec2, *_ = load()
        refuse_all(ec2[OHIO], "MaxSpotInstanceCountExceeded")
        refuse_all(ec2[WEST], "MaxSpotInstanceCountExceeded")
        with self.assertRaises(mod.LaunchRefused):
            launch(mod)
        self.assertEqual(mod.REFUSALS, {"fallback-spot-quota": 1, "spot-quota": 1})
        self.assertEqual(len(mod.fake_dynamo.deleted), 1, "nothing launched: the claim goes")

    def test_any_other_refusal_of_a_region_falls_back_and_is_counted_for_its_alarm(self):
        mod, ec2, *_ = load()
        refuse_all(ec2[OHIO], "UnauthorizedOperation")
        outcome, log = launch(mod)
        self.assertEqual(outcome, "launched")
        self.assertEqual(len(ec2[OHIO].attempts), 1)
        self.assertEqual(mod.REFUSALS, {"fallback-refused": 1})
        self.assertIn(f"leaving {OHIO} for the next region", log)

    def test_an_ambiguous_error_in_ohio_stops_the_walk_and_keeps_the_claim(self):
        mod, ec2, *_ = load()
        ec2[OHIO].ambiguous = True
        outcome, _ = launch(mod)
        self.assertEqual(outcome, "failed")
        self.assertEqual(ec2[WEST].launched, [], "it may have launched in Ohio: no second host elsewhere")
        self.assertEqual(mod.fake_dynamo.deleted, [])

    def test_with_us_west_1_first_the_order_is_reversed(self):
        mod, ec2, *_ = load(list(reversed(NETWORKS)))
        self.assertEqual(launch(mod)[0], "launched")
        self.assertEqual((len(ec2[WEST].launched), len(ec2[OHIO].launched)), (1, 0))


class ImageTests(Base):
    def cfg(self):
        return dict(T.REPOS[T.IMAGINE], image="imagine-runner")

    def test_each_region_launches_its_own_copy_of_the_prebuilt_image(self):
        mod, ec2, *_ = load()
        ec2[OHIO].images = [T.ami("ami-ohio-copy", "2026-10-12T10:00:00.000Z")]
        ec2[WEST].images = [T.ami("ami-west", "2026-10-12T09:20:00.000Z")]
        outcome, _ = launch(mod, repo=T.IMAGINE, cfg=self.cfg(), size="s")
        self.assertEqual(outcome, "launched")
        self.assertEqual(ec2[OHIO].launched[0]["ImageId"], "ami-ohio-copy")
        self.assertEqual(len(getattr(ec2[WEST], "image_queries", [])), 0, "the primary had one: no lookup elsewhere")

    def test_a_region_without_a_copy_yet_is_skipped_for_the_region_that_has_the_image(self):
        mod, ec2, *_ = load()
        ec2[WEST].images = [T.ami("ami-west", "2026-10-12T09:20:00.000Z")]
        outcome, log = launch(mod, repo=T.IMAGINE, cfg=self.cfg(), size="s")
        self.assertEqual(outcome, "launched")
        self.assertEqual(getattr(ec2[OHIO], "attempts", []), [], "no Canonical boot in Ohio while us-west-1 has the image")
        self.assertEqual(ec2[WEST].launched[0]["ImageId"], "ami-west")
        self.assertIn(f"skipping {OHIO}", log)
        self.assertEqual(mod.REFUSALS, {}, "a region skipped for its image is not a refusal")

    def test_with_the_image_nowhere_every_region_boots_canonicals_own(self):
        mod, ec2, *_ = load()
        outcome, log = launch(mod, repo=T.IMAGINE, cfg=self.cfg(), size="s")
        self.assertEqual(outcome, "launched")
        self.assertEqual(ec2[OHIO].launched[0]["ImageId"], f"ami-canonical-{OHIO}")
        self.assertIn("launching Canonical's Ubuntu 24.04 instead", log)

    def test_an_image_listing_that_fails_in_ohio_skips_ohio_when_us_west_1_has_one(self):
        mod, ec2, *_ = load()
        ec2[OHIO].image_error = T.Refused("UnauthorizedOperation")
        ec2[WEST].images = [T.ami("ami-west", "2026-10-12T09:20:00.000Z")]
        self.assertEqual(launch(mod, repo=T.IMAGINE, cfg=self.cfg(), size="s")[0], "launched")
        self.assertEqual(ec2[WEST].launched[0]["ImageId"], "ami-west")

    def test_a_quota_refusal_followed_only_by_regions_with_no_image_still_raises(self):
        mod, ec2, ssm, ssms, _ = load()
        refuse_all(ec2[OHIO], "MaxSpotInstanceCountExceeded")
        ssms[WEST].get_parameter = lambda **kw: (_ for _ in ()).throw(T.Refused("ThrottlingException"))
        with self.assertRaises(mod.LaunchRefused):
            launch(mod)
        self.assertEqual(mod.REFUSALS.get("spot-quota"), 1, "the job waits behind Ohio's quota: the alarmed reason")


class HandoffTests(Base):
    def test_the_credential_is_written_in_us_west_1_naming_the_ohio_hosts_arn(self):
        mod, ec2, control, ssms, _ = load()
        launch(mod)
        iid = ec2[OHIO].instances[0]["InstanceId"]
        (put,) = control.put
        self.assertEqual(ssms[OHIO].put, [], "the bootstrap credential never leaves the control region")
        self.assertIn({"Key": "InstanceArn", "Value": f"arn:aws:ec2:{OHIO}:123456789012:instance/{iid}"}, put["Tags"])

    def test_a_failed_handoff_terminates_the_host_in_its_own_region(self):
        mod, ec2, control, _, _ = load()
        control.fail_put = True
        outcome, _ = launch(mod)
        self.assertEqual(outcome, "failed")
        self.assertEqual(ec2[OHIO].terminated, [ec2[OHIO].instances[0]["InstanceId"]])
        self.assertEqual(ec2[WEST].terminated, [])


class FleetReadTests(Base):
    def host(self, iid, region_ec2, repo=T.COLTON, job="1", age=1):
        region_ec2.instances.append(T.instance(iid, repo, job, age))

    def test_hosts_in_both_regions_are_counted(self):
        mod, ec2, *_ = load()
        self.host("i-ohio", ec2[OHIO])
        self.host("i-west", ec2[WEST], job="2")
        self.assertEqual(sorted(i["InstanceId"] for i in mod.app_instances(T.COLTON)), ["i-ohio", "i-west"])
        self.assertEqual(sorted(i["InstanceId"] for i in mod.listed_instances(T.COLTON)), ["i-ohio", "i-west"])

    def test_a_read_that_fails_in_either_region_fails_closed(self):
        for broken in (OHIO, WEST):
            mod, ec2, *_ = load()
            self.host("i-ohio", ec2[OHIO])

            def broken_paginator(name, _region=broken):
                raise T.Refused("RequestLimitExceeded")
            ec2[broken].get_paginator = broken_paginator
            with self.assertRaises(T.Refused, msg=broken):
                mod.app_instances(T.COLTON)
            with self.assertRaises(T.Refused, msg=broken):
                mod.group_listing("dolphin", {T.DOLPHIN: dict(T.REPOS[T.DOLPHIN], budget_group="dolphin")})

    def test_a_reaped_host_is_terminated_in_the_region_it_lives_in(self):
        mod, ec2, *_ = load()
        self.host("i-west-old", ec2[WEST], age=400)
        self.host("i-ohio-old", ec2[OHIO], job="2", age=400)
        live = mod.app_instances(T.COLTON)
        with contextlib.redirect_stdout(io.StringIO()):
            mod.reap(T.COLTON, T.REPOS[T.COLTON], "PAT", live, {})
        self.assertEqual(ec2[WEST].terminated, ["i-west-old"])
        self.assertEqual(ec2[OHIO].terminated, ["i-ohio-old"])

    def test_a_host_never_listed_is_found_before_it_is_terminated(self):
        mod, ec2, *_ = load()
        self.host("i-west", ec2[WEST])
        mod.ec2.terminate_instances(InstanceIds=["i-west"])
        self.assertEqual((ec2[OHIO].terminated, ec2[WEST].terminated), ([], ["i-west"]))

    def test_spot_rerun_detection_finds_a_host_in_either_region(self):
        mod, ec2, *_ = load()
        self.host("i-0000000000000abcd", ec2[WEST])
        self.assertEqual(mod.our_host(T.COLTON, "i-0000000000000abcd")["InstanceId"], "i-0000000000000abcd")
        self.assertIsNone(mod.our_host(T.COLTON, "i-0000000000000ffff"), "in no region: not ours")


class ControlPlaneTests(Base):
    def test_the_control_plane_clients_are_us_west_1_and_ec2_is_every_runner_region(self):
        mod, _, _, _, made = load()
        for service in ("secretsmanager", "dynamodb", "cloudwatch", "lambda"):
            self.assertEqual({r for n, r in made if n == service}, {WEST}, service)
        self.assertEqual({r for n, r in made if n == "ec2"}, {OHIO, WEST})
        # SSM outside us-west-1 only for Canonical's public image parameter.
        self.assertEqual(mod.ssm.__dict__["_fake"].region, WEST)
        self.assertEqual(mod.CONTROL_REGION, WEST)
        self.assertEqual(mod.RUNNER_REGIONS, [OHIO, WEST])

    def test_launch_networks_that_do_not_match_the_runner_regions_are_refused(self):
        mod, *_ = load()
        for bad in ([], [{"region": OHIO}], [dict(NETWORKS[0], subnets=[])], NETWORKS + [NETWORKS[0]],
                    [NETWORKS[0], dict(NETWORKS[1], subnets=NETWORKS[0]["subnets"])]):
            with mock.patch.dict(os.environ, {"LAUNCH_NETWORKS": json.dumps(bad)}):
                with self.assertRaises(RuntimeError, msg=bad):
                    mod.launch_networks()

    def test_without_launch_networks_the_controller_is_us_west_1_alone_as_before(self):
        app, ec2, *_ = T.load_app()
        self.assertEqual(app.RUNNER_REGIONS, [WEST])
        (network,) = app.config()[1]
        self.assertEqual((network["region"], network["security_group_id"]), (WEST, "sg-app"))

    def test_the_host_reads_its_credential_in_us_west_1_by_name(self):
        self.assertIn("CONTROL_REGION=us-west-1\n", BOOTSTRAP)
        self.assertIn("ssm = boto3.client('ssm', region_name=sys.argv[2])", BOOTSTRAP)
        self.assertIn('BOOTSTRAP_CREDENTIAL=$(python3 - "$INSTANCE_ID" "$CONTROL_REGION" <<\'PY\'', BOOTSTRAP)
        self.assertIn("CONTROL_REGION = 'us-west-1'", APP.read_text())


def block(text, header):
    return re.search(re.escape(header) + r" \{\n.*?\n\}\n", text, re.S).group()


class TerraformTests(unittest.TestCase):
    POLICY = block(APP_TF, 'resource "aws_iam_role_policy" "runner_app_lambda"')
    INSTANCE = block(APP_TF, 'resource "aws_iam_role_policy" "runner_app_instance"')

    def statement(self, sid):
        match = re.search(rf'Sid\s+=\s+"{re.escape(sid)}"(.*?)\n      \}},', self.POLICY, re.S)
        self.assertIsNotNone(match, sid)
        return match.group(1)

    def test_ohio_first_then_us_west_1_each_with_its_app_runner_network(self):
        regions = json.loads(re.search(r"\n  runner_app_regions = (\[[^\]]*\])\n", APP_TF).group(1))
        # Ohio first since its raised spot quota was granted (runner-app.tf, runner_app_regions).
        self.assertEqual(regions, [OHIO, WEST])
        self.assertIn('"us-west-1" = { subnets = local.runner_launch_subnets, security_group = aws_security_group.runner_app[0] }', APP_TF)
        self.assertIn('"us-east-2" = { subnets = aws_subnet.ohio_runner, security_group = aws_security_group.ohio_runner_app[0] }', APP_TF)
        self.assertRegex(APP_TF, r"LAUNCH_NETWORKS\s+= jsonencode\(local\.runner_app_launch_networks\)")  # terraform fmt aligns it
        self.assertIn("runner_app_launch_networks = var.enable_github_runner ? [for r in local.runner_app_regions : {", APP_TF)

    def test_the_walk_starts_in_a_zone_the_region_has_and_keeps_every_other_zone(self):
        # A misspelt zone would silently leave the usual order.
        first = json.loads("{" + re.search(r"\n  runner_app_first_zone = \{(.*?)\}\n", APP_TF).group(1).replace(" = ", ": ") + "}")
        self.assertEqual(first, {OHIO: "us-east-2c"})
        self.assertIn(first[OHIO], json.loads(re.search(r"ohio_azs = (\[[^\]]*\])", (ROOT / "ohio.tf").read_text()).group(1)))
        networks = APP_TF.split("runner_app_launch_networks = ", 1)[1].split("}] : []", 1)[0]
        for op in ("==", "!="):
            self.assertIn(f'[for s in local.runner_app_networks[r].subnets : s if s.availability_zone {op} '
                          'lookup(local.runner_app_first_zone, r, "")]', networks)

    def test_the_environment_and_regions_are_checked_at_plan(self):
        fn = block(APP_TF, 'resource "aws_lambda_function" "runner_app"')
        self.assertIn("length(jsonencode(local.runner_app_env)) <= 4096", fn,
                      "Lambda counts the variables' JSON, escapes included, not the bare keys and values")
        env = re.search(r"runner_app_env = var.enable_github_runner \? \{(.*?)\n  \} : \{\}", APP_TF, re.S)
        self.assertIsNotNone(env)
        for gone in ("LAUNCH_SUBNETS", "SECURITY_GROUP_ID"):
            self.assertNotRegex(env.group(1), r"(?m)^\s+" + gone + r"\s+=", "%s would push the environment over 4 KB again" % gone)
        self.assertIn('contains(concat(local.runner_regions, ["us-west-1"]), r)', fn,
                      "fcvm's cleanup sweeps only those regions' expired bootstrap credentials")

    def test_every_ec2_arn_in_the_controllers_policy_follows_the_region_list(self):
        self.assertEqual(sorted(set(re.findall(r'arn:aws:ec2:([^:"]*):', self.POLICY))), ["${r}"])
        self.assertEqual(len(re.findall(r"for r in local\.runner_app_regions", self.POLICY)), 11)
        launch_net = self.statement("LaunchIntoRunnerSubnetsWithAppGroup")
        self.assertIn("concat(local.runner_app_subnet_arns, local.runner_app_sg_arns)", launch_net)
        self.assertIn('"ec2:Subnet" = local.runner_app_subnet_arns', self.statement("LaunchTaggedAppENI"))
        self.assertIn("flatten([for r in local.runner_app_regions : local.runner_app_networks[r].subnets[*].arn])", APP_TF)
        self.assertIn("[for r in local.runner_app_regions : local.runner_app_networks[r].security_group.arn]", APP_TF)

    def test_the_existing_conditions_stay(self):
        self.assertIn('"ec2:Owner" = [local.runner_app_ami_owner, "amazon"]', self.statement("LaunchCanonicalImagesOnly"))
        prebuilt = self.statement("LaunchPrebuiltRunnerImages")
        self.assertIn('"aws:ResourceTag/Purpose" = local.runner_app_image_purpose', prebuilt)
        instance = self.statement("LaunchTaggedAppInstance")
        self.assertIn('"ec2:MetadataHttpTokens" = "required"', instance)
        self.assertIn('"ec2:InstanceProfile" = aws_iam_instance_profile.runner_app[0].arn', instance)
        self.assertIn('"aws:ResourceTag/Role" = "github-app-runner"', self.statement("TerminateAppRunnersOnly"))
        self.assertIn('NotResource = [aws_iam_role.runner_app_instance[0].arn, aws_iam_role.runner_app_dolphin_labs[0].arn]', self.POLICY)
        describe = self.statement("DescribeInstances")
        self.assertIn('"aws:RequestedRegion" = local.runner_app_regions', describe)

    def test_the_control_plane_grants_stay_in_us_west_1(self):
        broker = self.statement("BrokerInstanceBoundBootstrapCredential")
        self.assertIn('Resource = "arn:aws:ssm:us-west-1:', broker)
        self.assertIn('"aws:RequestTag/InstanceArn" = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:', broker)
        self.assertIn('Resource = "arn:aws:ssm:us-west-1:', self.statement("DeleteBrokeredCredentialOnly"))
        for line in re.findall(r"arn:aws:(?:logs|ssm):[^:]*:", self.POLICY + self.INSTANCE):
            self.assertIn(line, ("arn:aws:logs:us-west-1:", "arn:aws:ssm:us-west-1:", "arn:aws:ssm:${r}:"), line)
        # The only per-region SSM reads are Canonical's public Ubuntu 24.04 parameters (amd64 and arm64).
        resolve = self.statement("ResolveUbuntuImage")
        self.assertIn("for r in local.runner_app_regions", resolve)
        self.assertIn('"arn:aws:ssm:${r}::parameter/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"', resolve)
        self.assertIn('"arn:aws:ssm:${r}::parameter/aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id"', resolve)
        # The host's own role: its credential is read in us-west-1, and only by the ARN of the instance asking.
        self.assertNotIn("${r}", self.INSTANCE)
        self.assertIn('"ssm:resourceTag/InstanceArn" = "$${ec2:SourceInstanceARN}"', self.INSTANCE)

    def test_ohios_spot_quota_holds_the_app_pool_on_top_of_what_it_held(self):
        self.assertIn("app_runner_pool_peak_vcpus  = 1024 + 512 + 512 + 512", APP_TF)
        self.assertIn("value        = 1536 + length(local.parallel_boxes) * local.parallel_box_max_vcpus + local.app_runner_pool_peak_vcpus", PBOX_TF)
        self.assertEqual(1536 + 8 * 192 + 1024 + 512 + 512 + 512, 5632)
        # us-west-1's, the fallback's, is kept as it was.
        self.assertIn("value        = max(local.app_runner_spot_quota_vcpus, data.aws_servicequotas_service_quota.app_runner_spot.value)", APP_TF)

    def test_a_region_that_refuses_outright_has_an_alarm_and_the_fallback_quota_does_not(self):
        alarm = block(APP_TF, 'resource "aws_cloudwatch_metric_alarm" "app_runner_region_refused"')
        self.assertIn('dimensions          = { Reason = "fallback-refused" }', alarm)
        self.assertIn('metric_name         = "LaunchRefusals"', alarm)
        quota = block(APP_TF, 'resource "aws_cloudwatch_metric_alarm" "app_runner_spot_quota"')
        self.assertIn('dimensions          = { Reason = "spot-quota" }', quota, "the alarmed series is unchanged")
        self.assertNotIn("fallback-spot-quota", re.sub(r"#[^\n]*", "", APP_TF))


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
