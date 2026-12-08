#!/usr/bin/env python3
"""Tests for sandbox-bench.tf, sandbox-bench/probe.py, and sandbox-bench/reaper.py."""
from __future__ import annotations

import datetime as dt
import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_module(rel_path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SandboxBenchTests(unittest.TestCase):
    def test_probe_runs_command_and_rejects_empty(self):
        probe = load_module("sandbox-bench/probe.py", "sb_probe")
        r_bad = probe.lambda_handler({}, None)
        self.assertEqual(r_bad["exit_code"], 2)

        r_ok = probe.lambda_handler({"cmd": "echo SB_PROBE_OK", "timeout_s": 10}, None)
        self.assertEqual(r_ok["exit_code"], 0)
        self.assertIn("SB_PROBE_OK", r_ok["stdout"])

    def test_reaper_terminates_only_stale_instances(self):
        reaper = load_module("sandbox-bench/reaper.py", "sb_reaper")
        now = dt.datetime(2026, 12, 8, 12, 0, 0, tzinfo=dt.timezone.utc)
        reservations = [
            {
                "Instances": [
                    {"InstanceId": "i-old", "LaunchTime": now - dt.timedelta(minutes=60)},
                    {"InstanceId": "i-fresh", "LaunchTime": now - dt.timedelta(minutes=10)},
                ]
            }
        ]
        self.assertEqual(reaper.find_stale_ids(reservations, now, 45), ["i-old"])

    def test_terraform_least_privilege_boundaries(self):
        tf = (ROOT / "sandbox-bench.tf").read_text()
        # OIDC locked strictly to ejc3/sandbox-bench main branch
        self.assertIn('"repo:ejc3@1694850/sandbox-bench@1488163181:ref:refs/heads/main"', tf)
        trust = tf[tf.index('resource "aws_iam_role" "sandbox_bench_runner"'):tf.index('resource "aws_iam_role_policy" "sandbox_bench_runner"')]
        self.assertNotIn("StringLike", trust)
        self.assertNotIn("*", trust.split("Condition")[1])
        # Deny-by-default secret policy
        self.assertIn("OnlyAdminsAndSandboxBenchRunner", tf)
        # The deny covers reading the value only, as every other secret here: denying GetResourcePolicy and
        # DescribeSecret to everyone also blinds IAM Access Analyzer (an ACCESS_DENIED finding on the secret).
        secret_policy = tf[tf.index('resource "aws_secretsmanager_secret_policy" "sandbox_bench_providers"'):tf.index('resource "aws_iam_role" "sandbox_bench_instance"')]
        self.assertRegex(secret_policy, r'Action\s+= "secretsmanager:GetSecretValue"')
        for action in ("GetResourcePolicy", "DescribeSecret", "ListSecretVersionIds"):
            self.assertNotIn(f'"secretsmanager:{action}"', secret_policy)
        # Explicit PassRole deny for any other role
        self.assertIn("NeverPassAnyOtherRole", tf)
        # Tag-scoped terminate and SSM SendCommand
        self.assertIn('"ec2:ResourceTag/Project" = "sandbox-bench"', tf)
        # Launch tags held to the benchmark's own keys and Name prefix, at RunInstances and CreateTags, so a
        # benchmark box can never carry a tag other systems trust (Name=nextjs-dev, Role=github-runner).
        self.assertIn('sandbox_bench_tag_keys = ["Name", "Project", "Purpose"]', tf)
        self.assertEqual(tf.count('"ForAllValues:StringEquals" = { "aws:TagKeys" = local.sandbox_bench_tag_keys }'), 3)
        self.assertIn('StringLike                  = { "aws:RequestTag/Name" = "sandbox-bench-*" }', tf)
        self.assertIn('StringLikeIfExists          = { "aws:RequestTag/Name" = "sandbox-bench-*" }', tf)
        # Spot, IMDSv2 and Amazon-owned images only
        run = tf[tf.index('Sid    = "RunTaggedSmallSpotInstances"'):tf.index('Sid    = "RunInstancesRootVolume"')]
        self.assertIn('"ec2:InstanceMarketType" = "spot"', run)
        self.assertIn('"ec2:MetadataHttpTokens" = "required"', run)
        self.assertIn('"aws:RequestTag/Project" = "sandbox-bench"', run)
        self.assertIn('"aws:RequestTag/Purpose" = "sandbox-bench"', run)
        self.assertIn('"aws:RequestTag/Name" = "sandbox-bench-*"', run)
        self.assertIn('StringEquals = { "ec2:Owner" = "amazon" }', tf)
        # The root volume is not required to carry a request tag (the benchmark tags only the instance)
        vol = tf[tf.index('Sid    = "RunInstancesRootVolume"'):tf.index('Sid      = "RunInstancesAmazonImagesOnly"')]
        self.assertNotIn("aws:RequestTag", vol)
        # Lambda roles write only their own log groups
        self.assertNotIn("service-role/AWSLambdaBasicExecutionRole", tf)
        # Reproducible zip mode
        self.assertIn('output_file_mode = "0664"', tf)


if __name__ == "__main__":
    unittest.main(buffer=True)
