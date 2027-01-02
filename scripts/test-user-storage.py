#!/usr/bin/env python3
"""Offline tests for per-user private S3 storage buckets and agent guidance (user-storage.tf)."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TF = (ROOT / "user-storage.tf").read_text()
POLICY_MD = (ROOT / "scripts/nextjs-pbox-policy.md").read_text()
NEXTJS_CT = (ROOT / "nextjs-ct-user-data.tf").read_text()


class UserStorageTests(unittest.TestCase):
    def test_one_bucket_per_nextjs_user_with_security_defaults(self):
        self.assertIn('for u in local.nextjs_users : u => "ejc3-user-storage-${u}-${data.aws_caller_identity.current.account_id}"', TF)
        self.assertIn("force_destroy = false", TF)
        for flag in ("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"):
            self.assertRegex(TF, rf"{flag}\s*=\s*true")
        self.assertIn('object_ownership = "BucketOwnerEnforced"', TF)
        self.assertIn('sse_algorithm = "AES256"', TF)
        self.assertNotIn("bucket_key_enabled", TF)

    def test_lifecycle_rules_use_supported_s3_waterfall(self):
        self.assertIn('id     = "abort-incomplete-multipart"', TF)
        self.assertIn("days_after_initiation = 7", TF)
        self.assertIn('id     = "scratch-expire-14d"', TF)
        self.assertIn('prefix = "scratch/"', TF)
        self.assertIn("days = 14", TF)
        self.assertIn('id     = "default-tiering"', TF)
        self.assertIn("object_size_greater_than = 131072", TF)
        self.assertIn('storage_class = "STANDARD_IA"', TF)
        self.assertIn("days          = 30", TF)
        self.assertIn('storage_class = "GLACIER_IR"', TF)
        self.assertIn("days          = 90", TF)
        # ONEZONE_IA -> GLACIER_IR is unsupported in S3 lifecycle.
        self.assertNotIn('storage_class = "ONEZONE_IA"', TF)

    def test_bucket_policy_grants_and_isolates_with_zero_role_policy_footprint(self):
        self.assertNotIn('resource "aws_iam_role_policy"', TF)
        self.assertNotIn('resource "aws_iam_role_policy_attachment"', TF)
        self.assertIn('Sid       = "OwnerContainerAllow"', TF)
        self.assertIn('Sid       = "MetalBoxesAllow"', TF)
        self.assertIn('Sid       = "DenyInsecureTransport"', TF)
        self.assertIn('"aws:SecureTransport" = "false"', TF)
        self.assertIn('Sid       = "OnlyOwnerAndAdminObjects"', TF)
        self.assertIn('Sid       = "OnlyOwnerAndAdminBucket"', TF)
        self.assertIn('"aws:userid" = "${aws_iam_role.nextjs_dev.unique_id}:ct-${each.key}"', TF)
        self.assertIn('each.key == "ejc3" ? [aws_iam_role.dev_server.arn] : []', TF)
        # AWS Config recorder and IAM Access Analyzer are exempted ONLY on bucket metadata, never on objects.
        objects_stmt = TF.split('Sid       = "OnlyOwnerAndAdminObjects"', 1)[1].split('Sid       = "OnlyOwnerAndAdminBucket"', 1)[0]
        bucket_stmt = TF.split('Sid       = "OnlyOwnerAndAdminBucket"', 1)[1]
        self.assertNotIn("user_storage_config_role_arn", objects_stmt)
        self.assertNotIn("user_storage_access_analyzer_role_arn", objects_stmt)
        self.assertIn("user_storage_config_role_arn", bucket_stmt)
        self.assertIn("user_storage_access_analyzer_role_arn", bucket_stmt)
        self.assertIn(
            'role/aws-service-role/access-analyzer.amazonaws.com/AWSServiceRoleForAccessAnalyzer"',
            TF,
        )
        self.assertIn("depends_on = [aws_s3_bucket_public_access_block.user_storage]", TF)
        # Member session policies must not deny access to user storage buckets.
        self.assertNotIn("ejc3-user-storage", NEXTJS_CT)

    def test_nextjs_pbox_policy_informs_agents_about_personal_bucket_and_lifecycle(self):
        self.assertIn("## Personal S3 bucket for large files, media, and archives", POLICY_MD)
        self.assertIn("ejc3-user-storage-$(whoami)-", POLICY_MD)
        self.assertIn("scratch/", POLICY_MD)
        self.assertIn("14 days", POLICY_MD)
        self.assertIn("Standard-IA", POLICY_MD)
        self.assertIn("30 days", POLICY_MD)
        self.assertIn("Glacier Instant Retrieval", POLICY_MD)
        self.assertIn("90", POLICY_MD)
        self.assertIn("--storage-class GLACIER_IR", POLICY_MD)
        self.assertNotRegex(POLICY_MD, r"\b\d{12}\b", "no AWS account ID in tracked guidance")


if __name__ == "__main__":
    unittest.main(buffer=True)
