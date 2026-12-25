# Mocked plans: no credentials, no network. scripts/test-family-owner-sign-in.py renders the policies and checks who may do what.
mock_provider "aws" {
  mock_resource "aws_organizations_policy" {
    defaults = { id = "p-example" }
  }
  override_data {
    target = data.aws_organizations_policies_for_target.there
    values = { ids = ["p-1", "p-2"] }
  }
}

mock_provider "aws" {
  alias = "there"
  override_data {
    target = data.aws_caller_identity.there
    values = { account_id = "111122223333", arn = "arn:aws:sts::111122223333:assumed-role/ExampleBootstrapRole/terraform" }
  }
}

variables {
  name                  = "family-prod"
  account_id            = "111122223333"
  management_account_id = "444455556666"
  admin_role_arn        = "arn:aws:iam::111122223333:role/ExampleBootstrapRole"
  roles                 = ["family-prod-recovery-operator", "family-prod-restore-person"]
  guardrails            = { target = "ou-example", name = "example-guardrails", content = "OnlyACertifiedHardwareKey NoCodeFromAnApp NorIsOneMade DenyAccessKeys" }
  how_many              = { everyday = 2, spare = 1 }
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
    condition     = length(aws_organizations_policy_attachment.rule) == 0 && aws_iam_account_password_policy.there.max_password_age == 0 && !aws_iam_account_password_policy.there.allow_users_to_change_password
    error_message = "The owner can still register, and no password runs out."
  }
}

run "the_rule_goes_on_with_every_key" {
  command = plan
  variables {
    rule_on = true
    attach  = true
  }
  assert {
    condition     = length(aws_organizations_policy_attachment.rule) == 1
    error_message = "The rule is on."
  }
}

run "not_with_one_missing" {
  command = plan
  variables {
    rule_on = true
    attach  = true
    keys    = { everyday = ["1111111111111111111111111111111111111111111111111111111111111111"], spare = ["3333333333333333333333333333333333333333333333333333333333333333"] }
  }
  expect_failures = [aws_organizations_policy_attachment.rule]
}

run "nor_with_one_too_many" {
  command = plan
  variables {
    rule_on = true
    attach  = true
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

run "the_spare_one_may_come_later" {
  command = plan
  variables {
    keys     = { everyday = [] }
    how_many = { everyday = 2 }
  }
  assert {
    condition     = length(aws_iam_user.owner) == 1
    error_message = "The everyday one alone."
  }
}

run "a_stolen_key_does_not_keep_the_rule_off" {
  command = plan
  variables {
    keys     = { everyday = ["1111111111111111111111111111111111111111111111111111111111111111"], spare = ["3333333333333333333333333333333333333333333333333333333333333333"] }
    how_many = { everyday = 1, spare = 1 }
    rule_on  = true
    attach   = true
  }
  assert {
    condition     = length(aws_organizations_policy_attachment.rule) == 1
    error_message = "With the number written down the rule goes on."
  }
}

run "never_a_sign_in_without_a_key" {
  command = plan
  variables { how_many = { everyday = 0, spare = 1 } }
  expect_failures = [var.how_many]
}

run "no_other_role_is_theirs" {
  command = plan
  variables { roles = ["OrganizationAccountAccessRole"] }
  expect_failures = [var.roles]
}

run "not_before_the_account_lets_in_hardware_keys_alone" {
  command = plan
  variables { guardrails = { target = "ou-example", name = "example-guardrails", content = "DenyIamUsersAndKeys" } }
  expect_failures = [var.guardrails]
}

run "no_eleventh_rule_on_the_account" {
  command = apply # the rule's own id is known only then; in the account it is there from the first step on
  variables {
    rule_on = true
    attach  = true
  }
  override_data {
    target = data.aws_organizations_policies_for_target.there
    values = { ids = ["p-1", "p-2", "p-3", "p-4", "p-5", "p-6", "p-7", "p-8", "p-9", "p-10"] }
  }
  expect_failures = [aws_organizations_policy_attachment.rule]
}

run "a_rule_that_somebody_took_off_is_not_put_back_silently" {
  command = plan # the run above has made the rule, so its id is known
  variables {
    rule_on = true
  }
  expect_failures = [aws_organizations_policy_attachment.rule]
}

run "and_nothing_is_said_while_it_is_there" {
  command = plan
  variables {
    rule_on = true
  }
  override_data {
    target = data.aws_organizations_policies_for_target.there
    values = { ids = ["p-1", "p-example"] }
  }
  assert {
    condition     = length(aws_organizations_policy_attachment.rule) == 1
    error_message = "The rule is on."
  }
}

run "the_rule_waits_while_any_key_is_taken" {
  command = plan
  variables {
    rule_on    = true
    attach     = true
    guardrails = { target = "ou-example", name = "example-guardrails", content = "NoCodeFromAnApp NorIsOneMade DenyAccessKeys" }
  }
  expect_failures = [aws_organizations_policy_attachment.rule]
}

run "only_a_key_that_is_there_is_excused" {
  command = plan
  variables { uncertified = ["9999999999999999999999999999999999999999999999999999999999999999"] }
  expect_failures = [var.uncertified]
}
