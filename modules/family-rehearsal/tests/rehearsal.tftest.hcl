# Mocked plans: no credentials, no network. scripts/test-family-rehearsal.py renders the policies and checks who may do what.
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
    issuer_url = "https://identity-rehearsal.example.com/aws-federation"
    audience   = "sts.amazonaws.com"
    subjects   = { broker = "identity-rehearsal:key-broker", copier = "identity-rehearsal:copier" }
  }
}

run "nothing_in_it_lasts" {
  command = plan
  assert {
    condition     = alltrue([for key in aws_kms_key.key : key.deletion_window_in_days == 7]) && length(aws_kms_key.key) == 3
    error_message = "Each key can be gone after AWS's shortest wait."
  }
  assert {
    condition = alltrue([for table in [aws_dynamodb_table.first, aws_dynamodb_table.second] :
    !table.deletion_protection_enabled && !table.stream_enabled && table.on_demand_throughput[0].max_write_request_units == 25])
    error_message = "The tables have no protection and no stream, and a bound on what they can cost."
  }
  assert {
    condition     = aws_s3_bucket.copies.force_destroy && aws_s3_bucket.copies.bucket == "family-stage-rehearsal-copies-111122223333"
    error_message = "The bucket goes with what is in it."
  }
  assert {
    condition = alltrue([for tags in concat([for key in aws_kms_key.key : key.tags], [for role in aws_iam_role.role : role.tags],
    [aws_dynamodb_table.first.tags, aws_dynamodb_table.second.tags, aws_s3_bucket.copies.tags, aws_cloudwatch_log_group.copies.tags]) : tags.Purpose == "family-stage-rehearsal"])
    error_message = "The budget counts by this tag."
  }
}

run "the_sign_in_goes_first_and_leaves_the_rest" {
  command = plan
  variables { sign_in = false }
  assert {
    condition     = length(aws_iam_openid_connect_provider.federation) == 0 && length(aws_iam_role.role) == 0 && length(aws_iam_role_policy.role) == 0
    error_message = "No provider and no role is left."
  }
  assert {
    condition     = length(aws_kms_key.key) == 3 && aws_dynamodb_table.first.name == "family-stage-rehearsal-key-locks"
    error_message = "The keys and tables stay until the next step."
  }
}

run "never_production" {
  command = plan
  variables { name = "family-prod" }
  expect_failures = [var.name]
}

run "never_stagings_issuer" {
  command = plan
  variables {
    federation = {
      issuer_url = "https://identity-stage.example.com/aws-federation"
      audience   = "sts.amazonaws.com"
      subjects   = { broker = "identity-stage:key-broker", copier = "identity-stage:copier" }
    }
  }
  expect_failures = [var.federation]
}

run "two_regions_or_none" {
  command = plan
  variables { regions = { first = "us-west-1", second = "us-west-1" } }
  expect_failures = [var.regions]
}

run "a_place_for_the_records_only_while_it_is_tried" {
  command = plan
  variables { tried = { restorer_role = "family-stage-recovery-practice", task_role = "family-stage-restore-rehearsal" } }
  assert {
    condition     = aws_s3_bucket.records[0].bucket == "family-stage-rehearsal-records-111122223333" && aws_s3_bucket.records[0].force_destroy && aws_s3_bucket.records[0].tags.Purpose == "family-stage-rehearsal"
    error_message = "It goes with the rest."
  }
}

run "no_other_role_is_let_in" {
  command = plan
  variables { tried = { restorer_role = "family-terraform", task_role = "family-stage-restore-rehearsal" } }
  expect_failures = [var.tried]
}
