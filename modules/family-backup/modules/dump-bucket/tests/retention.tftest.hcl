mock_provider "aws" {}

variables {
  name        = "family-backup-dumps-444455556666-us-west-2"
  kms_key_arn = "arn:aws:kms:us-west-2:444455556666:key/mrk-primary-dump"
}

run "retention_preserves_locked_versions_and_cleans_markers" {
  command = plan

  assert {
    condition = (
      aws_s3_bucket.this.object_lock_enabled &&
      !aws_s3_bucket.this.force_destroy &&
      one(aws_s3_bucket_ownership_controls.this.rule).object_ownership == "BucketOwnerEnforced" &&
      one(aws_s3_bucket_versioning.this.versioning_configuration).status == "Enabled" &&
      one(aws_s3_bucket_object_lock_configuration.this.rule).default_retention[0].mode == "COMPLIANCE" &&
      one(aws_s3_bucket_object_lock_configuration.this.rule).default_retention[0].days == 21
    )
    error_message = "Each dump bucket is bucket-owned, versioned and compliance-locked for 21 days."
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.this.block_public_acls &&
      aws_s3_bucket_public_access_block.this.block_public_policy &&
      aws_s3_bucket_public_access_block.this.restrict_public_buckets &&
      aws_s3_bucket_public_access_block.this.ignore_public_acls &&
      one(aws_s3_bucket_server_side_encryption_configuration.this.rule).apply_server_side_encryption_by_default[0].sse_algorithm == "aws:kms" &&
      one(aws_s3_bucket_server_side_encryption_configuration.this.rule).apply_server_side_encryption_by_default[0].kms_master_key_id == var.kms_key_arn &&
      !one(aws_s3_bucket_server_side_encryption_configuration.this.rule).bucket_key_enabled
    )
    error_message = "Each bucket is private with its own regional SSE-KMS configuration and a per-object encryption context."
  }

  assert {
    condition = (
      alltrue([for rule in aws_s3_bucket_lifecycle_configuration.this.rule : rule.status == "Enabled" && rule.filter[0].prefix == "dumps/"]) &&
      one([for rule in aws_s3_bucket_lifecycle_configuration.this.rule : rule if rule.id == "family-dump-retention"]).expiration[0].days == 21 &&
      one([for rule in aws_s3_bucket_lifecycle_configuration.this.rule : rule if rule.id == "family-dump-retention"]).noncurrent_version_expiration[0].noncurrent_days == 1 &&
      one([for rule in aws_s3_bucket_lifecycle_configuration.this.rule : rule if rule.id == "family-dump-retention"]).abort_incomplete_multipart_upload[0].days_after_initiation == 1 &&
      one([for rule in aws_s3_bucket_lifecycle_configuration.this.rule : rule if rule.id == "family-dump-expired-markers"]).expiration[0].expired_object_delete_marker
    )
    error_message = "There are separate current, noncurrent and expired-delete-marker lifecycle rules. Mock tests do not measure deletion latency."
  }
}
