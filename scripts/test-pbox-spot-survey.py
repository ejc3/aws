#!/usr/bin/env python3
"""The nightly pbox spot survey (scripts/pbox-spot-survey.py, pbox-spot-survey.tf), against fake EC2 and SSM clients:
only offered types are asked about, each flavor gets its home AZ and the best other AZs (score, then price), a failed
flavor is published with its error and fails the run, and a dry run writes nothing."""
import importlib.util
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "pbox-spot-survey.py"
TF = (ROOT / "pbox-spot-survey.tf").read_text()


class FakeError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Pages:
    def __init__(self, fn):
        self.fn = fn

    def paginate(self, **kw):
        return [self.fn(**kw)]


class FakeEC2:
    OFFERS = {"us-east-2": {"c8g.8xlarge", "c7g.8xlarge", "i8g.8xlarge"}, "us-west-2": {"c8g.8xlarge", "g5g.metal"}}
    ZONES = {"us-east-2": {"use2-az1": "us-east-2a", "use2-az3": "us-east-2c"}, "us-west-2": {"usw2-az4": "us-west-2d"}}
    PRICES = {("c8g.8xlarge", "us-east-2c"): 0.42, ("c7g.8xlarge", "us-east-2c"): 0.40, ("c8g.8xlarge", "us-east-2a"): 0.45,
              ("c8g.8xlarge", "us-west-2d"): 0.39, ("i8g.8xlarge", "us-east-2c"): 0.67, ("g5g.metal", "us-west-2d"): 0.62}
    asked = []

    def __init__(self, region):
        self.region = region

    def get_paginator(self, name):
        return Pages(getattr(self, name))

    def describe_instance_type_offerings(self, LocationType, Filters):
        want = set(Filters[0]["Values"])
        return {"InstanceTypeOfferings": [{"InstanceType": t} for t in sorted(self.OFFERS.get(self.region, set()) & want)]}

    def describe_availability_zones(self, AllAvailabilityZones):
        return {"AvailabilityZones": [{"ZoneId": i, "ZoneName": n} for i, n in self.ZONES[self.region].items()]}

    def describe_spot_price_history(self, InstanceTypes, ProductDescriptions, StartTime):
        return {"SpotPriceHistory": [{"InstanceType": t, "AvailabilityZone": az, "SpotPrice": str(p)}
                                     for (t, az), p in self.PRICES.items() if t in InstanceTypes and az.startswith(self.region)]}

    def get_spot_placement_scores(self, InstanceTypes, TargetCapacity, SingleAvailabilityZone, RegionNames):
        FakeEC2.asked.append((tuple(InstanceTypes), tuple(RegionNames)))
        if "i8g.8xlarge" in InstanceTypes:
            raise FakeError("InvalidParameterValue")
        scores = [{"Region": "us-east-2", "AvailabilityZoneId": "use2-az3", "Score": 9},
                  {"Region": "us-east-2", "AvailabilityZoneId": "use2-az1", "Score": 9},
                  {"Region": "us-west-2", "AvailabilityZoneId": "usw2-az4", "Score": 9}]
        return {"SpotPlacementScores": [s for s in scores if s["Region"] in RegionNames]}


class FakeSSM:
    puts = []

    def put_parameter(self, **kw):
        FakeSSM.puts.append(kw)


def load(flavors):
    env = {"REGIONS": "us-east-2,us-west-2", "HOME_REGION": "us-east-2", "HOME_AZ": "us-east-2c",
           "FLAVORS": json.dumps(flavors), "PARAMETER": "/infra/pbox-spot", "PARAMETER_REGION": "us-west-1"}
    with mock.patch.dict(os.environ, env):
        spec = importlib.util.spec_from_file_location("survey", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    mod.boto3 = mock.Mock(client=lambda svc, region_name: FakeEC2(region_name) if svc == "ec2" else FakeSSM())
    FakeEC2.asked, FakeSSM.puts = [], []
    return mod


class Survey(unittest.TestCase):
    def test_home_and_the_best_other_azs_by_score_then_price(self):
        mod = load({"compute-32": ["c8g.8xlarge", "c9g.8xlarge", "c7g.8xlarge"]})
        mod.lambda_handler({}, None)
        body = json.loads(FakeSSM.puts[0]["Value"])
        self.assertEqual(FakeSSM.puts[0]["Tier"], "Advanced")
        f = body["flavors"]["compute-32"]
        self.assertEqual(f["home"], [9, "us-east-2c", 0.4, "c7g.8xlarge"], "the cheapest type at home")
        self.assertEqual(f["best"], [[9, "us-west-2d", 0.39, "c8g.8xlarge"], [9, "us-east-2a", 0.45, "c8g.8xlarge"]])
        # c9g is offered nowhere here, so it is never asked about.
        self.assertEqual(FakeEC2.asked, [(("c7g.8xlarge", "c8g.8xlarge"), ("us-east-2", "us-west-2"))])

    def test_a_flavor_offered_only_elsewhere_asks_only_there(self):
        mod = load({"kvm-gpu-64": ["g5g.metal"]})
        mod.lambda_handler({}, None)
        f = json.loads(FakeSSM.puts[0]["Value"])["flavors"]["kvm-gpu-64"]
        self.assertEqual(f["home"], [None, "us-east-2c", None, None])
        self.assertEqual(f["best"], [[9, "us-west-2d", 0.62, "g5g.metal"]])
        self.assertEqual(FakeEC2.asked, [(("g5g.metal",), ("us-west-2",))])

    def test_a_failed_flavor_is_published_and_fails_the_run(self):
        mod = load({"compute-32": ["c8g.8xlarge"], "storage-32": ["i8g.8xlarge"]})
        with self.assertRaisesRegex(RuntimeError, "storage-32"):
            mod.lambda_handler({}, None)
        body = json.loads(FakeSSM.puts[0]["Value"])
        self.assertEqual(body["flavors"]["storage-32"], {"error": "InvalidParameterValue"})
        self.assertIn("home", body["flavors"]["compute-32"])

    def test_a_dry_run_writes_nothing(self):
        mod = load({"compute-32": ["c8g.8xlarge"]})
        self.assertTrue(mod.lambda_handler({"dry_run": True}, None)["dry_run"])
        self.assertEqual(FakeSSM.puts, [])


class Terraform(unittest.TestCase):
    def test_nightly_read_only_and_readable_by_the_dev_boxes(self):
        self.assertIn('schedule_expression = "cron(0 10 * * ? *)"', TF)
        policy = TF.split('resource "aws_iam_role_policy" "pbox_spot_survey"')[1].split("\n}\n")[0]
        actions = set(re.findall(r'"((?:ec2|ssm|logs):[A-Za-z]+)"', policy))
        self.assertEqual(actions, {"ec2:GetSpotPlacementScores", "ec2:DescribeSpotPriceHistory",
                                   "ec2:DescribeInstanceTypeOfferings", "ec2:DescribeAvailabilityZones",
                                   "ssm:PutParameter", "logs:CreateLogStream", "logs:PutLogEvents"})
        self.assertIn("Resource = aws_ssm_parameter.pbox_spot.arn", policy)
        status = (ROOT / "applied-status.tf").read_text()
        self.assertIn("Resource = [aws_ssm_parameter.parallel_box_region.arn, aws_ssm_parameter.pbox_spot.arn]", status)
        self.assertIn('FLAVORS          = jsonencode(local.pbox_flavors)', TF)


if __name__ == "__main__":
    unittest.main(verbosity=1)
