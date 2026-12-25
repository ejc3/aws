# Mocked plans: no credentials, no network. scripts/test-family-owner-sign-in.py renders the policies and checks who may do what.
mock_provider "aws" {}

mock_provider "aws" {
  alias = "there"
  override_data {
    target = data.aws_caller_identity.there
    values = { account_id = "111122223333", arn = "arn:aws:sts::111122223333:assumed-role/ExampleBootstrapRole/terraform" }
  }
}

variables {
  name           = "family-prod"
  account_id     = "111122223333"
  admin_role_arn = "arn:aws:iam::111122223333:role/ExampleBootstrapRole"
  roles          = ["family-prod-recovery-operator", "family-prod-restore-person"]
  keys = {
    everyday = ["1111111111111111111111111111111111111111111111111111111111111111", "2222222222222222222222222222222222222222222222222222222222222222"]
    spare    = ["3333333333333333333333333333333333333333333333333333333333333333"]
  }
}

run "two_users_and_the_rule_about_keys_come_first" {
  command = plan
  variables { keys = { everyday = [], spare = [] } }
  assert {
    condition     = toset([for user in aws_iam_user.owner : user.name]) == toset(["family-prod-owner", "family-prod-owner-spare"]) && alltrue([for user in aws_iam_user.owner : !user.force_destroy])
    error_message = "Two users, and none is taken away with its password and keys."
  }
  assert {
    condition     = aws_organizations_policy_attachment.registration.target_id == "111122223333" && length(aws_organizations_policy_attachment.rule) == 0
    error_message = "Only hardware keys can be registered from the beginning, and the owner still can."
  }
}

run "the_rule_goes_on_with_every_key" {
  command = plan
  variables { rule_on = true }
  assert {
    condition     = length(aws_organizations_policy_attachment.rule) == 1
    error_message = "The rule is on."
  }
}

run "not_with_one_missing" {
  command = plan
  variables {
    rule_on = true
    keys    = { everyday = ["1111111111111111111111111111111111111111111111111111111111111111"], spare = ["3333333333333333333333333333333333333333333333333333333333333333"] }
  }
  expect_failures = [aws_organizations_policy_attachment.rule]
}

run "nor_with_one_too_many" {
  command = plan
  variables {
    rule_on = true
    keys = {
      everyday = ["1111111111111111111111111111111111111111111111111111111111111111", "2222222222222222222222222222222222222222222222222222222222222222"]
      spare    = ["3333333333333333333333333333333333333333333333333333333333333333", "4444444444444444444444444444444444444444444444444444444444444444"]
    }
  }
  expect_failures = [aws_organizations_policy_attachment.rule]
}

run "no_key_for_both" {
  command = plan
  variables { keys = { everyday = ["1111111111111111111111111111111111111111111111111111111111111111"], spare = ["1111111111111111111111111111111111111111111111111111111111111111"] } }
  expect_failures = [var.keys]
}

run "production_has_a_spare_one" {
  command = plan
  variables { keys = { everyday = [] } }
  expect_failures = [var.keys]
}

run "no_other_role_is_theirs" {
  command = plan
  variables { roles = ["OrganizationAccountAccessRole"] }
  expect_failures = [var.roles]
}
