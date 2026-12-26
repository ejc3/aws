#!/usr/bin/env python3
"""lights-prod-archives.tf: the Lights production site's second copies of photos of gear and of own sequences. Two private,
versioned S3 buckets in the constellation account whose versions only the lifecycle or administration remove, inside the
30-day deletion window; a Worker user of production's own with exactly Rekognition DetectModerationLabels (us-west-1) and
put/delete under each archive's own prefix; its key only in production's container, and nothing of staging's in it."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "lights-prod-archives.tf").read_text()
PROD = (ROOT / "lights-prod.tf").read_text()
WRITERS = {p.name: p.read_text() for p in ROOT.glob("*.tf")}
NAMES = [
    "LIGHTS_OWN_ARCHIVE",
    "LIGHTS_PHOTOS_ARCHIVE",
    "LIGHTS_PHOTOS_AWS_ACCESS_KEY_ID",
    "LIGHTS_PHOTOS_AWS_SECRET_ACCESS_KEY",
    "LIGHTS_PHOTOS_REGION",
]


def code(text):
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def block(kind, name="lights_prod_archives", text=TF):
    m = re.search(
        r'^%s "%s" \{\n.*?^\}\n' % (re.escape(kind), re.escape(name)),
        code(text) + "\n",
        re.M | re.S,
    )
    assert m, (kind, name)
    return m.group()


class ArchiveTests(unittest.TestCase):
    def test_two_buckets_of_productions_own(self):
        table = re.search(r"lights_prod_archives = \{\n(.*?)\n  \}", TF, re.S).group(1)
        self.assertEqual(
            re.findall(
                r'^\s+([\w-]+)\s+= \{ bucket = "([\w-]+)-\$\{local\.constellation_account_id\}"',
                table,
                re.M,
            ),
            [
                ("gear-photos", "lights-gear-photos-archive-prod"),
                ("own-shows", "lights-own-shows-archive-prod"),
            ],
        )
        for name in ("lights_gear_photos_archive", "lights_own_shows_archive"):
            self.assertNotIn(
                "aws_s3_bucket.%s." % name, code(TF)
            )  # never staging's bucket

    def test_versioned_private_and_kept(self):
        self.assertIn("prevent_destroy = true", block('resource "aws_s3_bucket"'))
        self.assertIn(
            'status = "Enabled"', block('resource "aws_s3_bucket_versioning"')
        )
        pab = block('resource "aws_s3_bucket_public_access_block"')
        for k in (
            "block_public_acls",
            "block_public_policy",
            "ignore_public_acls",
            "restrict_public_buckets",
        ):
            self.assertRegex(pab, r"%s\s+= true" % k)

    def test_every_bucket_gets_every_rule(self):
        kinds = re.findall(
            r'^resource "(aws_s3_bucket\w*)" "(\w+)" \{\n(.*?)^\}',
            code(TF),
            re.M | re.S,
        )
        self.assertEqual(len(kinds), 7)
        for kind, name, body in kinds:
            self.assertRegex(
                body, r"(?m)^  for_each\s+= local\.lights_prod_archives$", kind
            )

    def test_only_versions_no_longer_current_expire_within_the_deletion_window(self):
        lc = block('resource "aws_s3_bucket_lifecycle_configuration"')
        self.assertEqual(lc.count("rule {"), 1)
        self.assertIn("noncurrent_version_expiration {", lc)
        self.assertIn("expired_object_delete_marker = true", lc)
        self.assertNotRegex(lc, r"\bdays\s+= ")  # never expires a current file
        self.assertNotIn("transition", lc)
        days = int(
            re.search(r"lights_prod_archives_noncurrent_days = (\d+)", TF).group(1)
        )
        self.assertTrue(1 <= days and 23 + days + 2 <= 30, days)

    def test_only_administration_and_the_erasure_job_remove_versions_and_only_administration_changes_the_rules(
        self,
    ):
        pol = block('resource "aws_s3_bucket_policy"')
        parts = {
            m.group(1): p
            for p in pol.split("\n      {\n")[1:]
            if (m := re.search(r'Sid\s+= "(\w+)"', p))
        }
        self.assertEqual(
            sorted(parts),
            [
                "DenyInsecureTransport",
                "OnlyAdministrationAndTheErasureJobRemoveVersions",
                "OnlyAdministrationChangesTheRules",
                "OnlyAdministrationReadsAFile",
            ],
        )
        self.assertEqual(
            re.findall(r'"(s3:\w+)"', parts["OnlyAdministrationReadsAFile"]),
            ["s3:GetObject", "s3:GetObjectVersion"],
        )
        self.assertIn(
            'Condition = { ArnNotLike = { "aws:PrincipalArn" = local.lights_gear_photos_archive_admins } }',
            parts["OnlyAdministrationReadsAFile"],
        )
        for statement in parts.values():
            self.assertRegex(statement, r'Effect\s+= "Deny"\s+Principal\s+= "\*"')
        versions = parts["OnlyAdministrationAndTheErasureJobRemoveVersions"]
        rules = parts["OnlyAdministrationChangesTheRules"]
        self.assertRegex(versions, r'Action\s+= "s3:DeleteObjectVersion"\n')
        self.assertIn(
            'Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.lights_gear_photos_archive_admins, [aws_iam_role.lights_erasure["prod"].arn]) } }',
            versions,
        )
        self.assertEqual(
            re.findall(r'"(s3:\w+)"', rules),
            [
                "s3:PutBucketVersioning",
                "s3:PutLifecycleConfiguration",
                "s3:PutBucketPolicy",
                "s3:DeleteBucketPolicy",
                "s3:DeleteBucket",
                "s3:PutBucketObjectLockConfiguration",
            ],
        )
        self.assertIn(
            'Condition = { ArnNotLike = { "aws:PrincipalArn" = local.lights_gear_photos_archive_admins } }',
            rules,
        )
        self.assertIn(
            '"aws:SecureTransport" = "false"', parts["DenyInsecureTransport"]
        )


class KeyTests(unittest.TestCase):
    def test_exactly_two_statements(self):
        doc = block('data "aws_iam_policy_document"')
        statements = doc.split("statement {")[1:]
        self.assertEqual(len(statements), 2)
        rek, s3 = statements
        self.assertIn('actions   = ["rekognition:DetectModerationLabels"]', rek)
        self.assertIn('variable = "aws:RequestedRegion"', rek)
        self.assertIn('actions   = ["s3:PutObject", "s3:DeleteObject"]', s3)
        self.assertIn('"${aws_s3_bucket.lights_prod_archives[k].arn}/${a.prefix}*"', s3)
        self.assertNotRegex(doc, r'"(rekognition|s3):\*"|"\*:\*"|DeleteObjectVersion')

    def test_the_user_is_productions_own_with_only_that_policy_here(self):
        self.assertIn(
            'name       = "lights-photos-worker-prod"', block('resource "aws_iam_user"')
        )
        self.assertEqual(code(TF).count('resource "aws_iam_user_policy"'), 1)
        self.assertIn(
            "policy   = data.aws_iam_policy_document.lights_prod_archives.json",
            block('resource "aws_iam_user_policy"'),
        )
        for kind in (
            "aws_iam_role",
            "aws_iam_policy_attachment",
            "aws_iam_user_policy_attachment",
            "aws_iam_group",
        ):
            self.assertNotIn('resource "%s"' % kind, TF)
        for kind, name, body in re.findall(
            r'^resource "(aws_\w+)" "(\w+)" \{\n(.*?)^\}', code(TF), re.M | re.S
        ):
            self.assertRegex(
                body, r"(?m)^  provider\s+= aws\.constellation$", "%s.%s" % (kind, name)
            )
        self.assertNotRegex(TF, r"\b\d{12}\b")

    def test_container_publishes_only_after_the_archives_and_writer_are_ready(self):
        version = block(
            'resource "aws_secretsmanager_secret_version"', "lights_prod", PROD
        )
        dependencies = re.search(r"depends_on = \[(.*?)\]", version, re.S)
        self.assertIsNotNone(dependencies)
        for protection in (
            "aws_iam_user_policy",
            "aws_s3_bucket_lifecycle_configuration",
            "aws_s3_bucket_ownership_controls",
            "aws_s3_bucket_policy",
            "aws_s3_bucket_server_side_encryption_configuration",
        ):
            self.assertIn(f"{protection}.lights_prod_archives,", dependencies.group(1))
        # The ledger, the key's right to write there, and the job that reads it (lights-erasure.tf).
        for needed in (
            "aws_iam_user_policy.lights_erasure_worker",
            "aws_s3_bucket_lifecycle_configuration.lights_erasure",
            "aws_s3_bucket_ownership_controls.lights_erasure",
            "aws_s3_bucket_policy.lights_erasure",
            "aws_s3_bucket_server_side_encryption_configuration.lights_erasure",
            "aws_s3_bucket_versioning.lights_erasure",
            "aws_scheduler_schedule.lights_erasure",
        ):
            self.assertIn(f"{needed},", dependencies.group(1))
        # The lifecycle and bucket policy wait for these protections in turn.
        lifecycle = block('resource "aws_s3_bucket_lifecycle_configuration"')
        policy = block('resource "aws_s3_bucket_policy"')
        self.assertIn(
            "depends_on = [aws_s3_bucket_versioning.lights_prod_archives]", lifecycle
        )
        self.assertIn(
            "depends_on = [aws_s3_bucket_public_access_block.lights_prod_archives]",
            policy,
        )

    def test_the_key_goes_only_to_productions_container(self):
        secrets = re.search(
            r"lights_prod_archive_secrets = \{(.*?)\n  \}", TF, re.S
        ).group(1)
        self.assertEqual(
            sorted(re.findall(r"^\s+(LIGHTS_[A-Z_]+)\s+=", secrets, re.M)), NAMES
        )
        self.assertNotIn('["stage"]', secrets)
        readers = [
            n
            for n, t in WRITERS.items()
            if "local.lights_prod_archive_secrets" in code(t)
        ]
        self.assertEqual(readers, ["lights-prod.tf"])
        env = re.search(
            r"lights_prod_worker_env = merge\((.*?)\n  \)\n", PROD, re.S
        ).group(1)
        self.assertIn("local.lights_prod_archive_secrets,", env)
        keys = [
            n
            for n, t in WRITERS.items()
            if "aws_iam_access_key.lights_prod_archives" in code(t)
        ]
        self.assertEqual(keys, ["lights-prod-archives.tf"])


if __name__ == "__main__":
    unittest.main(buffer=True)
