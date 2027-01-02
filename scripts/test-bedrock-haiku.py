#!/usr/bin/env python3
"""bedrock-haiku.tf: Claude Haiku 5.5 and no other model, for nextjs-dev-role and for one workflow on
dolphin-labs' main through GitHub OIDC. Offline: reads the Terraform source, calls nothing."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "bedrock-haiku.tf").read_text()


def block(kind, name):
    head = 'output "%s"' % name if kind == "output" else 'resource "%s" "%s"' % (kind, name)
    m = re.search(r"^%s \{\n.*?^\}" % re.escape(head), TF, re.S | re.M)
    assert m, "%s.%s missing" % (kind, name)
    return m.group()


def statements(name="bedrock_haiku_statements"):
    m = re.search(r"^  %s = \[\n(.*?)^  \]" % re.escape(name), TF, re.S | re.M)
    assert m, "local.%s missing" % name
    return m.group(1)


class GrantTests(unittest.TestCase):
    def test_invoke_is_haiku_5_5_only(self):
        self.assertIn('bedrock_haiku_model   = "anthropic.claude-haiku-5-5"', TF)
        self.assertIn('bedrock_haiku_profile = "us.${local.bedrock_haiku_model}"', TF)
        resources = re.findall(r'"(arn:aws:bedrock:[^"]+)"', statements())
        self.assertEqual(resources, [
            "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/${local.bedrock_haiku_profile}",
            "arn:aws:bedrock:*::foundation-model/${local.bedrock_haiku_model}",
        ])
        action_fields = re.findall(r'Action\s*=\s*(\[.*?\]|"[^"]+")', statements(), re.S)
        actions = set(re.findall(r'"([^"]+)"', " ".join(action_fields)))
        self.assertEqual(actions, {"bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream",
                                   "aws-marketplace:Subscribe", "aws-marketplace:ViewSubscriptions"})

    def test_first_use_subscribe_is_the_haiku_product_only(self):
        subscribe = re.search(r'Action    = "aws-marketplace:Subscribe".*?\n    \}', statements(), re.S)
        self.assertIsNotNone(subscribe)
        self.assertIn('"aws-marketplace:ProductId" = ["prod-6cyn7tgqazjhu"]', subscribe.group())

    def test_sonnet_statements_are_sonnet_5_6_and_staging_lights_only(self):
        self.assertIn('bedrock_sonnet_model   = "anthropic.claude-sonnet-5-6"', TF)
        self.assertIn('bedrock_sonnet_profile = "us.${local.bedrock_sonnet_model}"', TF)
        s = statements("bedrock_sonnet_statements")
        resources = re.findall(r'"(arn:aws:bedrock:[^"]+)"', s)
        self.assertEqual(resources, [
            "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/${local.bedrock_sonnet_profile}",
            "arn:aws:bedrock:*::foundation-model/${local.bedrock_sonnet_model}",
        ])
        action_fields = re.findall(r'Action\s*=\s*(\[.*?\]|"[^"]+")', s, re.S)
        actions = set(re.findall(r'"([^"]+)"', " ".join(action_fields)))
        self.assertEqual(actions, {"bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream",
                                   "aws-marketplace:Subscribe", "aws-marketplace:ViewSubscriptions"})
        subscribe = re.search(r'Action    = "aws-marketplace:Subscribe".*?\n    \}', s, re.S)
        self.assertIsNotNone(subscribe)
        self.assertIn('"aws-marketplace:ProductId" = ["prod-tte5djynnjkug"]', subscribe.group())

        # Attached ONLY to the Lights staging photo reader user, never box roles or production.
        referrers = sorted(
            tf.name for tf in ROOT.glob("*.tf")
            if "bedrock_sonnet_statements" in tf.read_text() and tf.name != "bedrock-haiku.tf"
        )
        self.assertEqual(referrers, ["lights-vision.tf"])
        vision = (ROOT / "lights-vision.tf").read_text()
        m = re.search(r'^resource "aws_iam_user_policy" "lights_vision_worker_sonnet" \{\n.*?^\}', vision, re.S | re.M)
        self.assertIsNotNone(m)
        self.assertIn('name   = "invoke-claude-sonnet-5-6"', m.group())
        self.assertIn("user   = aws_iam_user.lights_vision_worker.name", m.group())
        self.assertIn("Statement = local.bedrock_sonnet_statements", m.group())
        # Haiku grant and default staging container model stay on Haiku 5.5.
        self.assertIn('name   = "invoke-claude-haiku-5-5"', vision)
        self.assertIn("LIGHTS_BEDROCK_MODEL         = local.bedrock_haiku_profile", vision)
        self.assertNotIn("bedrock_sonnet", (ROOT / "lights-prod.tf").read_text())

    def test_every_role_gets_exactly_the_shared_statements(self):
        policy = block("aws_iam_role_policy", "box_bedrock_haiku")
        self.assertIn("Statement = local.bedrock_haiku_statements", policy)
        self.assertIn("for_each = local.bedrock_haiku_box_roles", block("aws_iam_role_policy", "box_bedrock_haiku"))
        self.assertNotIn('resource "aws_iam_role_policy" "mac_bedrock_haiku"', TF)
        # The roles' own files stay without Bedrock; the grant lives here.
        for tf in ("nextjs-dev.tf", "dev-ebs.tf", "wbox.tf", "member-wbox.tf", "claw-master-server.tf",
                   "mac-dev-secrets.tf", "benchmark-worker.tf", "browser-run-benchmark-worker.tf"):
            self.assertNotIn("bedrock:", (ROOT / tf).read_text(), tf)

    def test_every_box_role_without_bedrock_is_attached(self):
        roles = re.search(r"^  bedrock_haiku_box_roles = merge\(\n(.*?)^  \)", TF, re.S | re.M)
        self.assertIsNotNone(roles)
        # a per-instance role map (member wboxes) joins by a for expression over the resource
        attached = set(re.findall(r"aws_iam_role\.(\w+)(?:\[0\])?(?:\.id\b| :)", roles.group(1)))
        self.assertEqual(attached, {"nextjs_dev", "dev_ebs_only", "wbox", "member_wbox", "claw_master_server"})
        # Every instance profile's role is attached here, already has every anthropic.* model (dev_server),
        # is an administrator (jumpbox_admin), is a CI machine, is the Mac (SSM channels only), or is in the
        # Dolphin account (dolphin_redis, which calls no model), or is in the fcvm-fleet account
        # (its runtime hosts, tiles, renders hosts, gpuboxes and isolated image factory call no model), or is the boot-race ECS
        # container instance or dedicated benchmark driver worker (neither calls Bedrock models).
        not_here = {"dev_server", "jumpbox_admin", "runner", "runner_app_instance", "runner_app_dolphin_labs", "ami_builder", "runner_app_image_builder", "runner_app_packing",
                    "mac_instance", "dolphin_redis", "fcvm_fleet_host", "fcvm_fleet_tile",
                    "fcvm_fleet_prod_host", "fcvm_fleet_prod_tile", "fcvm_fleet_gpubox", "fcvm_fleet_renders", "fcvm_fleet_prod_renders", "fcvm_ami_builder",
                    "fcvm_ami_renders_builder", "fcvm_moves",
                    "boot_race_ecs_host", "benchmark_worker", "sandbox_bench_instance"}
        profile_roles = set()
        for tf in ROOT.glob("*.tf"):
            for m in re.finditer(r'^resource "aws_iam_instance_profile" "\w+" \{\n.*?^\}', tf.read_text(), re.S | re.M):
                profile_roles.update(re.findall(r"role\s*=\s*aws_iam_role\.(\w+)", m.group()))
        self.assertTrue(profile_roles, "no instance profiles found")
        self.assertEqual(profile_roles - not_here, attached)

    def test_factory_builder_has_no_bedrock_grant(self):
        roles = re.search(r"^  bedrock_haiku_box_roles = merge\(\n(.*?)^  \)", TF, re.S | re.M)
        self.assertIsNotNone(roles)
        self.assertNotIn("aws_iam_role.fcvm_ami_builder", roles.group(1))
        # The factory is isolated build infrastructure, not an interactive box.
        # Its dedicated policies must not add a model grant through another path.
        factory = (ROOT / "fcvm-fleet-ami-pipeline.tf").read_text()
        self.assertNotIn("bedrock", factory.lower())


class RetiredTests(unittest.TestCase):
    def test_no_github_role_for_the_news_pass_here(self):
        # The news pass runs in the Dolphin account (dolphin-aws news.tf); refresh-news.yml's role here was never used.
        self.assertNotIn("dolphin_labs_news_bedrock", TF)
        self.assertIn('dolphin_labs_main_sub = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:ref:refs/heads/main"', TF)
        self.assertIn('bedrock_haiku_region  = "us-west-2"', TF)


if __name__ == "__main__":
    unittest.main(verbosity=2, buffer=True)
