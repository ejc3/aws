#!/usr/bin/env python3
"""The nightly pbox spot survey (scripts/pbox-spot-survey.py, pbox-spot-survey.tf), against fake EC2 and SSM clients:
only offered types are asked about, each flavor gets its home AZ and the best other AZs (score, then price), a failed
flavor is published with its error and fails the run, and a dry run writes nothing."""
import importlib.util
import json
import os
import re
import sys
import types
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
    top_two_only = False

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

    def get_spot_placement_scores(self, InstanceTypes, TargetCapacity, SingleAvailabilityZone, RegionNames,
                                  MaxResults=10, NextToken=None):
        FakeEC2.asked.append((tuple(InstanceTypes), tuple(RegionNames)))
        if "i8g.8xlarge" in InstanceTypes:
            raise FakeError("InvalidParameterValue")
        scores = [{"Region": "us-west-2", "AvailabilityZoneId": "usw2-az4", "Score": 9},
                  {"Region": "us-east-2", "AvailabilityZoneId": "use2-az1", "Score": 9},
                  {"Region": "us-east-2", "AvailabilityZoneId": "use2-az3", "Score": 9}]
        scores = [s for s in scores if s["Region"] in RegionNames]
        if FakeEC2.top_two_only and len(RegionNames) > 1:
            # As the real API with many AZs tied: only its top answers, the home AZ left out, and no further page.
            return {"SpotPlacementScores": scores[:2]}
        # Two to a page, so the home AZ (last) is only on the second page.
        start = int(NextToken or 0)
        page = {"SpotPlacementScores": scores[start:start + 2]}
        if start + 2 < len(scores):
            page["NextToken"] = str(start + 2)
        return page


class FakeSSM:
    puts = []

    def put_parameter(self, **kw):
        FakeSSM.puts.append(kw)


def load(flavors):
    env = {"REGIONS": "us-east-2,us-west-2", "HOME_REGION": "us-east-2", "HOME_AZ": "us-east-2c",
           "FLAVORS": json.dumps(flavors), "PARAMETER": "/infra/pbox-spot", "PARAMETER_REGION": "us-west-1"}
    # CI has no boto3: the module imports a fake one, whose client() hands out the fakes above.
    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda svc, region_name: FakeEC2(region_name) if svc == "ec2" else FakeSSM()
    with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules, {"boto3": fake_boto3}):
        spec = importlib.util.spec_from_file_location("survey", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    FakeEC2.asked, FakeSSM.puts, FakeEC2.top_two_only = [], [], False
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
        # c9g is offered nowhere here, so it is never asked about; the home AZ came on the second page.
        self.assertEqual(FakeEC2.asked, [(("c7g.8xlarge", "c8g.8xlarge"), ("us-east-2", "us-west-2"))] * 2)
        self.assertEqual(f["types"], 2, "fewer than three types asked: AWS scores that low by construction")

    def test_a_home_az_left_out_of_the_top_answers_is_asked_for_alone(self):
        mod = load({"compute-32": ["c8g.8xlarge", "c7g.8xlarge"]})
        FakeEC2.top_two_only = True
        mod.lambda_handler({}, None)
        f = json.loads(FakeSSM.puts[0]["Value"])["flavors"]["compute-32"]
        self.assertEqual(f["home"][:2], [9, "us-east-2c"])
        self.assertEqual(FakeEC2.asked[-1], (("c7g.8xlarge", "c8g.8xlarge"), ("us-east-2",)))

    def test_a_flavor_offered_only_elsewhere_asks_only_there(self):
        mod = load({"kvm-gpu-64": ["g5g.metal"]})
        mod.lambda_handler({}, None)
        f = json.loads(FakeSSM.puts[0]["Value"])["flavors"]["kvm-gpu-64"]
        self.assertEqual(f["home"], [None, "us-east-2c", None, None])
        self.assertEqual(f["best"], [[9, "us-west-2d", 0.62, "g5g.metal"]])
        self.assertEqual(f["types"], 1)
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
    unittest.main(verbosity=1, buffer=True)
