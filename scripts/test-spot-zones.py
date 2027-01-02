#!/usr/bin/env python3
"""Spot prices of every zone (scripts/spot-zones.py, spot-zones.tf), against what AWS answered on 2027-01-01 for two types
in two regions (scripts/fixtures): one region failing, a type not offered, a zone without a price, the mean by time, when
scores are asked again, what counts as a complete record, and the role's rights."""
import contextlib
import datetime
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
RECORDED = json.loads((ROOT / "scripts" / "fixtures" / "spot-zones-2027-01-01.json").read_text())
TF = (ROOT / "spot-zones.tf").read_text()
UTC = datetime.timezone.utc
NOW = datetime.datetime(2027, 1, 1, 19, 20, tzinfo=UTC)
GROUPS = {"amd": {"types": ["c8a.metal-24xl"], "also": ["m8a.metal-24xl", "r8a.metal-24xl"]},
          "arm": {"types": ["c8g.metal-48xl"], "also": ["m8g.metal-48xl", "r8g.metal-48xl"]}}
WEST = ["us-west-1", "us-west-2"]


class Refused(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class AWS:
    """The recorded answers; `down` regions and, with `no_scores`, the score question are refused."""

    def __init__(self):
        self.down, self.no_scores, self.asked, self.object, self.no_price = set(), False, [], None, set()
        self.unscored, self.not_offered = set(), set()   # regions the score answer leaves out; (type, region)

    def client(self, service, region_name=None, config=None):
        return FakeS3(self) if service == "s3" else FakeEC2(self, region_name)


class FakeS3:
    def __init__(self, aws):
        self.aws = aws

    def get_object(self, Bucket, Key):
        if self.aws.object is None:
            raise Refused("AccessDenied")   # what S3 says of a missing object to a role that may not list
        return {"Body": io.BytesIO(self.aws.object)}

    def put_object(self, Bucket, Key, Body, **_):
        self.aws.object = Body


class FakeEC2:
    def __init__(self, aws, region):
        self.aws, self.region, self.recorded = aws, region, RECORDED["regions"][region]

    def get_paginator(self, name):
        return types.SimpleNamespace(paginate=getattr(self, name))

    def describe_availability_zones(self, AllAvailabilityZones):
        if self.region in self.aws.down:
            raise Refused("RequestLimitExceeded")
        return {"AvailabilityZones": [{"ZoneName": n, "ZoneId": i} for n, i in self.recorded["zones"].items()]}

    def describe_instance_type_offerings(self, LocationType, Filters):
        # Recorded for the two listed types. The others of a group stand wherever the listed one does, as they did.
        others = {t: g["also"] for g in GROUPS.values() for t in g["types"]}
        for t, zone in [(t, z) for first, z in self.recorded["offered"] for t in [first, *others[first]]]:   # one to a page
            if t in Filters[0]["Values"] and (t, self.region) not in self.aws.not_offered:
                yield {"InstanceTypeOfferings": [{"InstanceType": t, "Location": zone}]}

    def describe_instance_types(self, InstanceTypes):
        return {"InstanceTypes": [{"InstanceType": t, "VCpuInfo": {"DefaultCores": self.recorded["cores"][t]}}
                                  for t in InstanceTypes]}   # a type the region lacks is refused by AWS: KeyError here

    def describe_spot_price_history(self, InstanceTypes, ProductDescriptions, StartTime):
        for key, rows in self.recorded["history"].items():   # newest first, as recorded
            t, zone = key.split()
            if t in InstanceTypes and (t, zone) not in self.aws.no_price:
                yield {"SpotPriceHistory": [
                    {"InstanceType": t, "AvailabilityZone": zone, "SpotPrice": price,
                     "Timestamp": datetime.datetime.strptime(at, "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC)} for at, price in rows]}

    def get_spot_placement_scores(self, InstanceTypes, TargetCapacity, SingleAvailabilityZone, RegionNames, MaxResults):
        self.aws.asked.append((tuple(InstanceTypes), tuple(RegionNames)))
        if self.aws.no_scores:
            raise Refused("MaxConfigLimitExceeded")
        recorded = next(v for t, v in RECORDED["scores"].items() if t in InstanceTypes)
        return {"SpotPlacementScores": [{"AvailabilityZoneId": z, "Region": r, "Score": s}
                                        for z, r, s in recorded if r in RegionNames and r not in self.aws.unscored]}


class Case(unittest.TestCase):
    def setUp(self):
        self.aws = AWS()
        # CI has no boto3.
        boto3, botocore, config = (types.ModuleType(n) for n in ("boto3", "botocore", "botocore.config"))
        boto3.client, config.Config = self.aws.client, lambda **_: None
        env = {"GROUPS": json.dumps(GROUPS), "REGION_SETS": json.dumps([WEST]), "BUCKET": "b", "KEY": "zones.json"}
        with mock.patch.dict(os.environ, env), mock.patch.dict(
                sys.modules, {"boto3": boto3, "botocore": botocore, "botocore.config": config}):
            spec = importlib.util.spec_from_file_location("spot_zones", ROOT / "scripts" / "spot-zones.py")
            self.mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.mod)

    def run_at(self, now=NOW, event=None):
        """(the handler's answer, the metric line or None)."""
        out = io.StringIO()
        with mock.patch.object(self.mod, "utc_now", return_value=now), contextlib.redirect_stdout(out):
            answer = self.mod.lambda_handler(event or {}, None)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        return answer, next((line for line in lines if "_aws" in line), None)

    def record(self):
        return json.loads(self.aws.object)

    def row(self, t, zone):
        return next(z for z in self.record()["zones"] if (z["type"], z["zone"]) == (t, zone))


class Record(Case):
    def test_every_offered_zone_has_its_price_figures_and_score(self):
        _, metric = self.run_at()
        record = self.record()
        self.assertEqual(record["generated_at"], "2027-01-01T19:20:00Z")
        self.assertEqual(sorted((z["type"], z["zone"]) for z in record["zones"]),
                         sorted((t, z) for r in RECORDED["regions"].values() for t, z in r["offered"]))
        self.assertEqual(self.row("c8g.metal-48xl", "us-west-1c"), {
            "type": "c8g.metal-48xl", "region": "us-west-1", "zone": "us-west-1c", "zone_id": "usw1-az3", "cores": 192,
            "price": 0.9516, "core_hour": 0.004956, "mean_7d": 0.9516, "high_7d": 0.9516, "mean_30d": 0.9516,
            "high_30d": 0.9516, "history_days": 30.0, "score_group": "arm", "score_types": 3,
            "score": next(s for z, _, s in RECORDED["scores"]["c8g.metal-48xl"] if z == "usw1-az3"),
            "score_at": "2027-01-01T19:20:00Z"})
        self.assertEqual(metric["Complete"], 1)
        self.assertEqual(metric["bytes"], len(self.aws.object))

    def test_a_type_a_region_does_not_offer_is_listed_there_and_has_no_row(self):
        self.run_at()
        self.assertEqual(self.record()["regions"], {"us-west-1": {"not_offered": ["c8a.metal-24xl"]}, "us-west-2": {"not_offered": []}})
        self.assertEqual({z["region"] for z in self.record()["zones"] if z["type"] == "c8a.metal-24xl"}, {"us-west-2"})

    def test_a_zone_without_a_price_is_a_row_of_nulls(self):
        self.aws.no_price = {("c8a.metal-24xl", "us-west-2b")}
        _, metric = self.run_at()
        row = self.row("c8a.metal-24xl", "us-west-2b")
        self.assertEqual([row[k] for k in ("price", "core_hour", "mean_7d", "high_7d", "mean_30d", "high_30d", "history_days")],
                         [None] * 6 + [0.0])
        self.assertIsNotNone(row["score"])
        self.assertEqual(metric["Complete"], 1, "AWS having no price is an answer, not a failure")

    def test_a_failed_region_is_named_and_the_other_is_published(self):
        self.aws.down = {"us-west-1"}
        _, metric = self.run_at()
        self.assertEqual(self.record()["regions"]["us-west-1"], {"error": "RequestLimitExceeded"})
        self.assertEqual({z["region"] for z in self.record()["zones"]}, {"us-west-2"})
        self.assertEqual((metric["Complete"], metric["missing"]), (0, ["us-west-1"]))

    def test_with_no_region_the_record_is_left_to_grow_old(self):
        self.run_at()
        before = self.aws.object
        self.aws.down = set(WEST)
        with self.assertRaisesRegex(RuntimeError, "no region"):
            self.run_at(NOW + datetime.timedelta(minutes=5))
        self.assertEqual(self.aws.object, before)

    def test_a_dry_run_answers_with_the_record_and_writes_nothing(self):
        answer, metric = self.run_at(event={"dry_run": True})
        self.assertEqual(len(answer["zones"]), 10)
        self.assertEqual((self.aws.object, metric), (None, None))


class Means(Case):
    def test_a_price_counts_for_as_long_as_it_stood_and_from_before_the_window(self):
        day = lambda n: NOW - datetime.timedelta(days=n)
        # 9 stood until the eighth day; 2 was in force when the week opened and stood 5 days of it; 5 the last 2.
        mean, high, covered = self.mod.over_window([(day(20), 9.0), (day(8), 2.0), (day(2), 5.0)], NOW, 7)
        self.assertAlmostEqual(mean, (5 * 2 + 2 * 5) / 7)
        self.assertEqual((high, covered), (5.0, 7.0))
        # A type first sold three days ago: three days are covered, not seven.
        mean, _, covered = self.mod.over_window([(day(3), 4.0)], NOW, 7)
        self.assertEqual((mean, covered), (4.0, 3.0))

    def test_the_recorded_prices_sampled_every_minute_give_the_same_mean(self):
        self.run_at()
        rows = [(datetime.datetime.strptime(at, "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC), float(p))
                for at, p in RECORDED["regions"]["us-west-2"]["history"]["c8a.metal-24xl us-west-2b"]]
        for days in (7, 30):
            samples, i = [], 0
            for minute in range(days * 1440):   # newest first, like the rows: the price in force during that minute
                at = NOW - datetime.timedelta(minutes=minute + 1)
                while rows[i][0] > at:
                    i += 1
                samples.append(rows[i][1])
            row = self.row("c8a.metal-24xl", "us-west-2b")
            self.assertAlmostEqual(row["mean_%dd" % days], sum(samples) / len(samples), places=3)
            self.assertEqual(row["high_%dd" % days], max(samples))


class Scores(Case):
    def test_the_same_few_questions_each_with_three_types_and_once_an_hour(self):
        self.run_at()
        first = list(self.aws.asked)
        self.assertEqual(first, [(tuple(sorted(g["types"] + g["also"])), tuple(WEST)) for g in GROUPS.values()])
        for minutes in range(5, 55, 5):
            self.run_at(NOW + datetime.timedelta(minutes=minutes))
        self.assertEqual(self.aws.asked, first, "fresh scores are kept")
        self.assertEqual(self.row("c8g.metal-48xl", "us-west-1a")["score_at"], "2027-01-01T19:20:00Z")
        self.run_at(NOW + datetime.timedelta(minutes=60))
        self.assertEqual(self.aws.asked, first * 2)
        self.assertEqual(self.row("c8g.metal-48xl", "us-west-1a")["score_at"], "2027-01-01T20:20:00Z")

    def test_refused_scores_keep_their_old_time_and_end_the_record_being_complete_after_three_hours(self):
        self.run_at()
        score = self.row("c8g.metal-48xl", "us-west-1a")["score"]
        self.aws.no_scores = True
        _, metric = self.run_at(NOW + datetime.timedelta(hours=2))
        row = self.row("c8g.metal-48xl", "us-west-1a")
        self.assertEqual((row["score"], row["score_at"], metric["Complete"]), (score, "2027-01-01T19:20:00Z", 1))
        _, metric = self.run_at(NOW + datetime.timedelta(hours=3))
        self.assertEqual(metric["Complete"], 0)

    def test_prices_are_published_when_scores_were_never_read(self):
        self.aws.no_scores = True
        _, metric = self.run_at()
        row = self.row("c8g.metal-48xl", "us-west-1c")
        self.assertEqual((row["price"], row["score"], row["score_at"], metric["Complete"]), (0.9516, None, None, 0))


    def test_a_zone_with_fewer_than_three_types_of_the_group_has_no_score_and_says_why(self):
        # us-west-1 on 2027-01-01: c7a.8xlarge without m7a and r7a, scored 1 and 2 beside 9 everywhere in us-west-2.
        self.aws.not_offered = {("m8g.metal-48xl", "us-west-1"), ("r8g.metal-48xl", "us-west-1")}
        _, metric = self.run_at()
        row = self.row("c8g.metal-48xl", "us-west-1a")
        self.assertEqual((row["score"], row["score_types"]), (None, 1))
        self.assertEqual(self.row("c8g.metal-48xl", "us-west-2a")["score"], 9)
        self.assertEqual(metric["Complete"], 1)


    def test_empty_score_answer_preserves_cached_scores_and_retries_next_run(self):
        self.run_at()
        score = self.row("c8g.metal-48xl", "us-west-1a")["score"]
        self.aws.unscored = set(WEST)
        self.run_at(NOW + datetime.timedelta(minutes=60))
        row = self.row("c8g.metal-48xl", "us-west-1a")
        self.assertEqual((row["score"], row["score_at"]), (score, "2027-01-01T19:20:00Z"))
        asked_after_empty = len(self.aws.asked)
        self.aws.unscored = set()
        self.run_at(NOW + datetime.timedelta(minutes=65))
        self.assertGreater(len(self.aws.asked), asked_after_empty)
        self.assertEqual(self.row("c8g.metal-48xl", "us-west-1a")["score_at"], "2027-01-01T20:25:00Z")


class EmptyAnswers(Case):
    """AWS answers without an error and with nothing in it."""

    def test_a_region_without_scores_offers_or_prices_is_not_complete(self):
        everything = {(t, zone) for t, zone in RECORDED["regions"]["us-west-1"]["offered"]}
        for name, value in (("unscored", {"us-west-1"}), ("no_price", everything),
                            ("not_offered", {(t, "us-west-1") for g in GROUPS.values() for t in g["types"]})):
            with self.subTest(name):
                self.aws.object = None
                with mock.patch.object(self.aws, name, value):
                    _, metric = self.run_at()
                self.assertEqual(metric["Complete"], 0)


class Terraform(unittest.TestCase):
    def test_the_role_only_reads_ec2_and_writes_its_own_record(self):
        policy = TF.split('resource "aws_iam_role_policy" "spot_zones"')[1].split("\n}\n")[0]
        self.assertEqual(set(re.findall(r'"([a-z0-9]+:[A-Za-z*]+)"', policy)), {
            "ec2:GetSpotPlacementScores", "ec2:DescribeSpotPriceHistory", "ec2:DescribeInstanceTypeOfferings",
            "ec2:DescribeInstanceTypes", "ec2:DescribeAvailabilityZones", "s3:GetObject", "s3:PutObject",
            "logs:CreateLogStream", "logs:PutLogEvents"})
        self.assertEqual(policy.count('Resource = "*"'), 1)

    def test_the_four_us_regions_and_the_alarm_reads_the_metric_the_script_writes(self):
        sets = json.loads(re.search(r"spot_zones_region_sets = (\[\[.*\]\])", TF).group(1))
        self.assertEqual(sorted(sum(sets, [])), ["us-east-1", "us-east-2", "us-west-1", "us-west-2"])
        alarm = TF.split('resource "aws_cloudwatch_metric_alarm" "spot_zones"')[1]
        script = (ROOT / "scripts" / "spot-zones.py").read_text()
        for name in re.findall(r'(?:namespace|metric_name)\s+= "(\w+)"', alarm):
            self.assertIn('"%s"' % name, script)
        self.assertIn("FILL(complete, 0)", alarm)

    def test_readers_tls_concurrency_and_async_retries_are_hardened(self):
        self.assertIn("aws_iam_role.nextjs_dev.arn", TF)
        self.assertIn("aws_iam_role.dev_server.arn", TF)
        self.assertIn('"aws:SecureTransport" = "false"', TF)
        self.assertIn("reserved_concurrent_executions = 1", TF)
        self.assertIn("maximum_retry_attempts       = 0", TF)


if __name__ == "__main__":
    unittest.main(buffer=True)
