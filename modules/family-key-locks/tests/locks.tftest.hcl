# Mocked plans: no credentials, no network. scripts/test-family-key-locks.py renders the same policies and checks who may
# do what; these check what the module creates and what it refuses to be given.
mock_provider "aws" {}

mock_provider "aws" {
  alias = "first"
  override_data {
    target = data.aws_caller_identity.first
    values = { account_id = "111122223333", arn = "arn:aws:sts::111122223333:assumed-role/ExampleBootstrapRole/terraform" }
  }
  override_data {
    target = data.aws_region.first
    values = { region = "us-west-1" }
  }
}

mock_provider "aws" {
  alias = "second"
  override_data {
    target = data.aws_caller_identity.second
    values = { account_id = "111122223333", arn = "arn:aws:sts::111122223333:assumed-role/ExampleBootstrapRole/terraform" }
  }
  override_data {
    target = data.aws_region.second
    values = { region = "us-west-2" }
  }
}

variables {
  name           = "family-stage"
  account_id     = "111122223333"
  regions        = { first = "us-west-1", second = "us-west-2" }
  admin_role_arn = "arn:aws:iam::111122223333:role/ExampleBootstrapRole"
  federation = {
    oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/identity.example.com/aws-federation"
    audience          = "sts.amazonaws.com"
    subject           = "example-directory"
  }
}

run "both_tables_keep_no_history_and_cannot_be_deleted" {
  command = plan
  assert {
    condition = alltrue([for t in [aws_dynamodb_table.first, aws_dynamodb_table.second] : (
      t.name == "family-stage-key-locks" && t.hash_key == "id" && t.range_key == null && !t.stream_enabled &&
      t.deletion_protection_enabled && length(t.replica) == 0 &&
      length(t.global_secondary_index) == 0 && [for a in t.attribute : [a.name, a.type]] == [["id", "S"]]
    )])
    error_message = "Each table holds items by id alone, with no stream, replica or index, and is protected from deletion."
  }
  assert {
    condition     = aws_dynamodb_resource_policy.first.policy == local.table_policies[0] && aws_dynamodb_resource_policy.second.policy == local.table_policies[1]
    error_message = "Each table carries its own policy."
  }
  assert {
    condition     = aws_organizations_policy.guard.content == local.guard_policy && aws_organizations_policy_attachment.guard.target_id == "111122223333"
    error_message = "The guard is on the environment's account."
  }
  assert {
    condition = (aws_organizations_policy.outsiders.content == local.outsiders_policy && aws_organizations_policy.outsiders.type == "RESOURCE_CONTROL_POLICY" &&
    aws_organizations_policy_attachment.outsiders.target_id == "111122223333")
    error_message = "Principals outside the account are refused on the environment's account."
  }
  assert {
    condition     = aws_iam_role.locks.name == "family-stage-key-locks" && aws_iam_role.locks.assume_role_policy == local.trust_policy && aws_iam_role_policy.locks.policy == local.role_policy
    error_message = "The role is the service's own, with its own policy."
  }
}

run "one_region_twice_is_refused" {
  command = plan
  variables { regions = { first = "us-west-1", second = "us-west-1" } }
  expect_failures = [var.regions]
}

run "a_provider_in_another_region_is_refused" {
  command = plan
  variables { regions = { first = "us-west-1", second = "us-east-1" } }
  expect_failures = [aws_dynamodb_table.second]
}

run "another_accounts_federation_or_administrator_is_refused" {
  command = plan
  variables {
    admin_role_arn = "arn:aws:iam::444455556666:role/ExampleBootstrapRole"
    federation = {
      oidc_provider_arn = "arn:aws:iam::444455556666:oidc-provider/identity.example.com"
      audience          = "sts.amazonaws.com"
      subject           = "example-directory"
    }
  }
  expect_failures = [var.admin_role_arn, var.federation]
}

run "costumes_staging_has_tables_and_a_role_of_its_own" {
  command = plan
  variables {
    name = "costume-stage"
  }
  assert {
    condition = (aws_dynamodb_table.first.name == "costume-stage-key-locks" && aws_dynamodb_table.second.name == "costume-stage-key-locks" &&
    aws_iam_role.locks.name == "costume-stage-key-locks")
    error_message = "Costume's staging has its own two tables and role."
  }
  assert {
    condition     = !strcontains("${local.guard_policy}${local.outsiders_policy}${local.role_policy}", "family-stage")
    error_message = "Costume's rules name nothing of Family's."
  }
}

run "another_apps_name_is_refused" {
  command = plan
  variables {
    name = "costume-prod"
  }
  expect_failures = [var.name]
}
