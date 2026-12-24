# Mocked plans: no credentials, no network. scripts/test-family-key-copies.py renders the same policies and checks who may do
# what; these check what the module creates and what it refuses to be given.
mock_provider "aws" {}

mock_provider "aws" {
  alias = "copies"
  override_data {
    target = data.aws_caller_identity.copies
    values = { account_id = "111122223333", arn = "arn:aws:sts::111122223333:assumed-role/ExampleBootstrapRole/terraform" }
  }
  override_data {
    target = data.aws_region.copies
    values = { region = "us-west-1" }
  }
}

variables {
  name           = "family-stage"
  account_id     = "111122223333"
  region         = "us-west-1"
  admin_role_arn = "arn:aws:iam::111122223333:role/ExampleBootstrapRole"
  federation = {
    oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/identity.example.com/aws-federation"
    audience          = "sts.amazonaws.com"
    subject           = "example-directory:copier"
  }
}

run "a_copy_is_locked_for_ten_days_and_ended_by_a_second_line" {
  command = plan
  assert {
    condition = (
      aws_s3_bucket.copies.object_lock_enabled && !aws_s3_bucket.copies.force_destroy &&
      one(one(aws_s3_bucket_object_lock_configuration.copies.rule).default_retention).mode == "COMPLIANCE" &&
      one(one(aws_s3_bucket_object_lock_configuration.copies.rule).default_retention).days == 10 &&
      one(aws_s3_bucket_versioning.copies.versioning_configuration).status == "Enabled"
    )
    error_message = "Every copy is locked for 10 days, in compliance mode, by the bucket."
  }
  assert {
    condition = { for r in aws_s3_bucket_lifecycle_configuration.copies.rule : one(r.filter).prefix => one(r.expiration).days if one(r.filter).prefix != "" } == {
      "copies/" = 21, "canary/" = 21, "deletions/" = 46
    }
    error_message = "S3's own rules end the copies at 21 days and the deletion records after their 45."
  }
  assert {
    condition = alltrue([for r in aws_s3_bucket_lifecycle_configuration.copies.rule :
      one(r.noncurrent_version_expiration).noncurrent_days == 1 && r.status == "Enabled" if one(r.filter).prefix != ""
    ])
    error_message = "A version behind a marker ends a day later."
  }
}

run "the_policies_are_the_tested_ones" {
  command = plan
  assert {
    condition = (
      aws_s3_bucket_policy.copies.policy == local.bucket_policy && aws_iam_role.copier.assume_role_policy == local.copier_trust &&
      aws_iam_role_policy.copier.policy == local.copier_policy && aws_organizations_policy.guard.content == local.guard_policy &&
      aws_organizations_policy_attachment.guard.target_id == "111122223333"
    )
    error_message = "What is created carries the policies that the offline test decides."
  }
  assert {
    condition = alltrue([
      aws_s3_bucket_public_access_block.copies.block_public_acls, aws_s3_bucket_public_access_block.copies.block_public_policy,
      aws_s3_bucket_public_access_block.copies.ignore_public_acls, aws_s3_bucket_public_access_block.copies.restrict_public_buckets,
    ])
    error_message = "Nothing in the bucket is public."
  }
  assert {
    condition     = aws_cloudwatch_log_group.minutes.retention_in_days == 30 && aws_cloudwatch_log_stream.directory.name == "directory"
    error_message = "The minutes' log is kept for 30 days, in one stream."
  }
}

run "the_brokers_own_subject_is_refused" {
  command = plan
  variables {
    federation = {
      oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/identity.example.com/aws-federation"
      audience          = "sts.amazonaws.com"
      subject           = "example-directory:key-broker"
    }
  }
  expect_failures = [var.federation]
}

run "another_accounts_provider_or_administrator_is_refused" {
  command = plan
  variables {
    admin_role_arn = "arn:aws:iam::444455556666:role/ExampleBootstrapRole"
    federation = {
      oidc_provider_arn = "arn:aws:iam::444455556666:oidc-provider/identity.example.com"
      audience          = "sts.amazonaws.com"
      subject           = "example-directory:copier"
    }
  }
  expect_failures = [var.admin_role_arn, var.federation]
}

run "a_provider_in_another_region_is_refused" {
  command = plan
  variables { region = "us-east-1" }
  expect_failures = [aws_s3_bucket.copies]
}
