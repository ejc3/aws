# Mocked plans: no credentials, no network. scripts/test-family-database-key.py checks who may do what.
mock_provider "aws" {}

mock_provider "aws" {
  alias = "primary"
  override_data {
    target = data.aws_caller_identity.primary
    values = { account_id = "111122223333", arn = "arn:aws:sts::111122223333:assumed-role/ExampleBootstrapRole/terraform" }
  }
  override_data {
    target = data.aws_region.primary
    values = { region = "us-west-1" }
  }
}

mock_provider "aws" {
  alias = "replica"
  override_data {
    target = data.aws_caller_identity.replica
    values = { account_id = "111122223333", arn = "arn:aws:sts::111122223333:assumed-role/ExampleBootstrapRole/terraform" }
  }
  override_data {
    target = data.aws_region.replica
    values = { region = "us-west-2" }
  }
}

variables {
  account_id      = "111122223333"
  regions         = { primary = "us-west-1", replica = "us-west-2" }
  admin_role_name = "ExampleBootstrapRole"
  stack_role_name = "example-prod-terraform"
}

run "one_key_in_two_regions_with_the_tested_policy" {
  command = plan
  assert {
    condition = (
      aws_kms_key.primary.multi_region && aws_kms_key.primary.enable_key_rotation && aws_kms_key.primary.deletion_window_in_days == 30 &&
      aws_kms_replica_key.replica.deletion_window_in_days == 30 && !aws_kms_key.primary.bypass_policy_lockout_safety_check &&
      aws_kms_key.primary.policy == local.key_policy && aws_kms_replica_key.replica.policy == local.key_policy &&
      aws_kms_alias.primary.name == "alias/family-prod-database" && aws_kms_alias.replica.name == "alias/family-prod-database"
    )
    error_message = "The database's key is one multi-Region key with a replica, each with the tested policy."
  }
  assert {
    condition     = aws_organizations_policy.guard.type == "SERVICE_CONTROL_POLICY" && aws_organizations_policy_attachment.guard.target_id == "111122223333"
    error_message = "The rule is on the production account alone."
  }
}

run "one_region_twice_is_refused" {
  command = plan
  variables { regions = { primary = "us-west-1", replica = "us-west-1" } }
  expect_failures = [var.regions]
}

run "a_provider_in_another_region_is_refused" {
  command = plan
  variables { regions = { primary = "us-west-1", replica = "us-east-1" } }
  expect_failures = [aws_kms_replica_key.replica]
}

run "another_role_than_the_administering_one_is_refused" {
  command = plan
  variables { admin_role_name = "ExampleOtherRole" }
  expect_failures = [aws_kms_key.primary]
}

run "a_wildcard_role_is_refused" {
  command = plan
  variables { stack_role_name = "example-*" }
  expect_failures = [var.stack_role_name]
}
