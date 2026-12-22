#!/usr/bin/env python3
"""lights-gear-photos.tf: the Lights Worker's photos of gear. A private R2 bucket with no public domain, never destroyed;
a versioned S3 archive in the constellation account whose versions only the lifecycle or administration remove, inside
the 30-day deletion window; a Worker user in the constellation account with exactly Rekognition DetectModerationLabels
(us-west-1) and put/delete on the archive's gear-photos/ prefix; its key only in the staging container; and an hourly
alarm on constellation-alerts."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "lights-gear-photos.tf").read_text()
VISION = (ROOT / "lights-vision.tf").read_text()
NAMES = ["LIGHTS_PHOTOS_ARCHIVE", "LIGHTS_PHOTOS_AWS_ACCESS_KEY_ID", "LIGHTS_PHOTOS_AWS_SECRET_ACCESS_KEY", "LIGHTS_PHOTOS_REGION"]


def code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def block(kind, name, text=TF):
    m = re.search(r'^%s "%s" \{\n.*?^\}\n' % (re.escape(kind), re.escape(name)), code(text) + "\n", re.M | re.S)
    assert m, (kind, name)
    return m.group()


class BucketTests(unittest.TestCase):
    def test_r2_bucket_is_private_and_never_destroyed(self):
        b = block('resource "cloudflare_r2_bucket"', "lights_gear_photos")
        self.assertIn("prevent_destroy = true", b)
        self.assertRegex(TF, r'lights_gear_photos_bucket\s+= "lights-gear-photos"')
        d = block('resource "cloudflare_r2_managed_domain"', "lights_gear_photos")
        self.assertIn("enabled     = false", d)
        for kind in ("cloudflare_r2_custom_domain", "cloudflare_account_token", "cloudflare_r2_bucket_lifecycle"):
            self.assertNotIn('resource "%s"' % kind, TF)

    def test_archive_is_versioned_private_and_kept(self):
        self.assertIn("prevent_destroy = true", block('resource "aws_s3_bucket"', "lights_gear_photos_archive"))
        self.assertIn('status = "Enabled"', block('resource "aws_s3_bucket_versioning"', "lights_gear_photos_archive"))
        pab = block('resource "aws_s3_bucket_public_access_block"', "lights_gear_photos_archive")
        for k in ("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"):
            self.assertRegex(pab, r"%s\s+= true" % k)

    def test_archive_expires_only_versions_no_longer_current_within_the_deletion_window(self):
        lc = block('resource "aws_s3_bucket_lifecycle_configuration"', "lights_gear_photos_archive")
        self.assertEqual(lc.count("rule {"), 1)
        self.assertIn("noncurrent_version_expiration {", lc)
        self.assertIn("expired_object_delete_marker = true", lc)
        self.assertNotRegex(lc, r"\bdays\s+= ")  # never expires a current photo
        self.assertNotIn("transition", lc)
        days = int(re.search(r"lights_gear_photos_noncurrent_days\s+= (\d+)", TF).group(1))
        self.assertTrue(1 <= days and 23 + days + 2 <= 30, days)

    def test_only_administration_removes_versions_or_changes_the_rules(self):
        pol = block('resource "aws_s3_bucket_policy"', "lights_gear_photos_archive")
        for action in ("s3:DeleteObjectVersion", "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration",
                       "s3:PutBucketPolicy", "s3:DeleteBucket"):
            self.assertIn('"%s"' % action, pol)
        self.assertIn('Condition = { ArnNotLike = { "aws:PrincipalArn" = local.lights_gear_photos_archive_admins } }', pol)
        # One exception, for versions alone: the job that carries out a person's deletion (lights-erasure.tf).
        self.assertEqual(re.findall(r'\S*"aws:PrincipalArn" = concat\((.*?)\) \}', pol),
                         ['local.lights_gear_photos_archive_admins, [aws_iam_role.lights_erasure["stage"].arn]'])
        versions = pol[pol.index('"OnlyAdministrationAndTheErasureJobRemoveVersions"'):pol.index('"OnlyAdministrationChangesTheRules"')]
        self.assertIn('Action    = "s3:DeleteObjectVersion"', versions)
        self.assertIn('"aws:SecureTransport" = "false"', pol)


class GrantTests(unittest.TestCase):
    def test_exactly_two_statements(self):
        doc = block('data "aws_iam_policy_document"', "lights_gear_photos_worker")
        statements = doc.split("statement {")[1:]
        self.assertEqual(len(statements), 2)
        rek, s3 = statements
        self.assertIn('actions   = ["rekognition:DetectModerationLabels"]', rek)
        self.assertIn('variable = "aws:RequestedRegion"', rek)
        self.assertIn("values   = [local.lights_gear_photos_region]", rek)
        self.assertIn('actions   = ["s3:PutObject", "s3:DeleteObject"]', s3)
        self.assertIn('resources = ["${aws_s3_bucket.lights_gear_photos_archive.arn}/${local.lights_gear_photos_prefix}*"]', s3)
        self.assertNotRegex(doc, r'"(rekognition|s3):\*"|"\*:\*"|DeleteObjectVersion')
        self.assertRegex(TF, r'lights_gear_photos_region\s+= "us-west-1"')

    def test_the_user_is_in_the_constellation_account_with_only_that_policy(self):
        found = re.findall(r'^resource "(aws_\w+)" "(\w+)" \{\n(.*?)^\}', code(TF), re.M | re.S)
        self.assertGreaterEqual(len(found), 11)
        for kind, name, body in found:
            self.assertRegex(body, r"(?m)^  provider\s+= aws\.constellation$", "%s.%s" % (kind, name))
        self.assertIn("policy   = data.aws_iam_policy_document.lights_gear_photos_worker.json",
                      block('resource "aws_iam_user_policy"', "lights_gear_photos_worker"))
        self.assertEqual(code(TF).count('resource "aws_iam_user_policy"'), 1)
        for kind in ("aws_iam_role", "aws_iam_policy_attachment", "aws_iam_user_policy_attachment", "aws_iam_group"):
            self.assertNotIn('resource "%s"' % kind, TF)
        self.assertNotRegex(TF, r"\b\d{12}\b")

    def test_lights_vision_key_is_not_extended(self):
        self.assertNotIn("rekognition", code(VISION))


class KeyTests(unittest.TestCase):
    def test_staging_key_goes_only_to_the_staging_container(self):
        self.assertIn('stage = { user = "lights-photos-worker-stage", worker = "lights-stage", container = "workers-stage/lights/terraform" }', TF)
        key = block('resource "aws_iam_access_key"', "lights_gear_photos_worker")
        self.assertIn('startswith(each.value.container, each.key == "prod" ? "workers-prod/" : "workers-stage/")', key)
        secrets = re.search(r"lights_gear_photos_stage_secrets = \{(.*?)\n  \}", TF, re.S).group(1)
        self.assertEqual(sorted(re.findall(r"^\s+(LIGHTS_PHOTOS_[A-Z_]+)\s+=", secrets, re.M)), NAMES)
        self.assertIn('aws_iam_access_key.lights_gear_photos_worker["stage"]', secrets)
        ver = block('resource "aws_secretsmanager_secret_version"', "lights_vision_worker", VISION)
        # The photos' names are merged into the staging Worker's container (other maps, own shows', may follow).
        self.assertRegex(ver, r"jsonencode\(merge\(local\.lights_gear_photos_stage_secrets,")


class AlarmTests(unittest.TestCase):
    def test_hourly_volume_alarm_notifies_constellation_alerts(self):
        alarm = block('resource "aws_cloudwatch_metric_alarm"', "lights_gear_photos_moderation_volume")
        self.assertIn("threshold           = local.lights_gear_photos_hourly_alarm", alarm)
        self.assertIn('namespace           = "AWS/Rekognition"', alarm)
        self.assertIn('metric_name         = "SuccessfulRequestCount"', alarm)
        self.assertIn('dimensions          = { Operation = "DetectModerationLabels" }', alarm)
        self.assertIn("period              = 3600", alarm)
        self.assertIn("alarm_actions       = [data.aws_sns_topic.constellation_alerts.arn]", alarm)
        self.assertIn("var.aws_region == local.lights_gear_photos_region", alarm)
        self.assertIn("lights_gear_photos_hourly_alarm = 200", TF)


class DocsTests(unittest.TestCase):
    def test_agents_md_says_it(self):
        agents = (ROOT / "AGENTS.md").read_text()
        i = agents.index("- **Lights' photos of gear**")
        bullet = agents[i:agents.index("\n- **", i + 4)]
        for text in ("lights-gear-photos.tf", "lights-gear-photos", "lights-photos-worker-stage", "us-west-1",
                     "workers-stage/lights/terraform", "lights-gear-photos-moderation-volume", "-replace=", *NAMES):
            self.assertIn(text, bullet)


if __name__ == "__main__":
    unittest.main(buffer=True)
