# Mocked plans: no credentials, no network. scripts/test-family-recovery-key.py renders the same policies and checks who may do
# what (that they are the ones attached too: a plan doesn't know the key's ARN yet); these check what the module creates and what it refuses to be given.
mock_provider "aws" {}
mock_provider "archive" {}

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
  name              = "family-stage"
  account_id        = "111122223333"
  region            = "us-west-1"
  admin_role_arn    = "arn:aws:iam::111122223333:role/ExampleBootstrapRole"
  copies            = { bucket = "family-stage-key-copies-111122223333", log_group = "/family/family-stage-key-copies" }
  operator_role_arn = "arn:aws:iam::444455556666:role/ExampleJumpboxRole"
  rules_on          = true
  opened_key        = "example-key"
  alarm_topic_arn   = "arn:aws:sns:us-west-1:111122223333:example-alerts"
  restores = {
    cluster         = "family-stage-restores"
    vpc             = "vpc-0123456789abcdef0"
    subnets         = ["subnet-0123456789abcdef0"]
    security_groups = ["sg-0123456789abcdef0"]
    topic           = "family-stage-restore-uses"
    runner          = { family = "family-stage-restore-keys", role = "family-stage-restore-keys", containers = ["restore"] }
  }
}

run "an_rsa_key_that_waits_thirty_days_for_its_end" {
  command = plan
  assert {
    condition = (
      aws_kms_key.recovery.customer_master_key_spec == "RSA_4096" && aws_kms_key.recovery.key_usage == "ENCRYPT_DECRYPT" &&
      aws_kms_key.recovery.deletion_window_in_days == 30 && !aws_kms_key.recovery.bypass_policy_lockout_safety_check &&
      aws_kms_key.recovery.policy == local.key_policy
    )
    error_message = "The recovery key is an RSA key for sealing, with the tested policy."
  }
  assert {
    condition = (
      alltrue([for r in aws_iam_role.function : r.assume_role_policy == local.function_trust]) &&
      { for k, r in aws_iam_role.taken : k => r.assume_role_policy } == { restore = local.restore_trust, operator = local.person_trust, key_end = local.person_trust } &&
      aws_iam_role.taken["restore"].name == "family-stage-key-copies-restore" && alltrue([for r in aws_iam_role.taken : r.max_session_duration == 3600]) &&
      aws_iam_role_policy.all["approver"].policy == local.approver_policy && aws_iam_role_policy.all["check"].policy == local.check_policy &&
      aws_iam_role_policy.all["operator"].policy == local.operator_policy
    )
    error_message = "Each role has its tested trust and policy, and the restore's has the name that the bucket lets read."
  }
  assert {
    condition = (
      toset(keys(aws_dynamodb_table.table)) == toset(["approvals", "uses"]) && alltrue([for table in aws_dynamodb_table.table : table.deletion_protection_enabled]) &&
      alltrue([for name, policy in aws_dynamodb_resource_policy.table : policy.policy == local.table_policy[name]])
    )
    error_message = "The approvals and their uses are kept, each with its tested policy."
  }
  assert {
    condition = (
      toset(keys(aws_lambda_function.function)) == toset(["approver", "handout", "check"]) &&
      alltrue([for name, f in aws_lambda_function.function : f.handler == "${name}.handler" && f.publish != true]) &&
      !contains(keys(local.function.approver.settings), "RESTORE_ROLE") && keys(local.sessions) == ["trial"] && local.programs.runner.purposes == ["trial"]
    )
    error_message = "Three functions, the one that approves without the restore's role, and a session for a trial only."
  }
  assert {
    condition = (
      toset(keys(aws_cloudwatch_metric_alarm.refused)) == toset(["approver", "handout"]) && aws_cloudwatch_metric_alarm.check_silent.treat_missing_data == "breaching" &&
      alltrue([for a in concat(values(aws_cloudwatch_metric_alarm.refused), [aws_cloudwatch_metric_alarm.check, aws_cloudwatch_metric_alarm.check_silent]) : a.actions_enabled != false && a.alarm_actions == toset([var.alarm_topic_arn])])
    )
    error_message = "A refused try, a finding of the hourly look and its silence each tell the owner."
  }
}

run "both_rules_are_on_the_one_account" {
  command = plan
  assert {
    condition = (
      aws_organizations_policy.guard.type == "SERVICE_CONTROL_POLICY" &&
      aws_organizations_policy.outsiders.type == "RESOURCE_CONTROL_POLICY" &&
      toset(keys(aws_organizations_policy_attachment.rule)) == toset(["guard", "outsiders"]) &&
      alltrue([for a in aws_organizations_policy_attachment.rule : a.target_id == "111122223333"])
    )
    error_message = "The two rules are the tested ones, attached to the copies' account."
  }
}

run "a_reviewed_change_takes_them_off_and_leaves_them_written" {
  command = plan
  variables { rules_on = false }
  assert {
    condition     = length(aws_organizations_policy_attachment.rule) == 0 && aws_organizations_policy.guard.name == "family-stage-recovery-key-guard"
    error_message = "Off means detached, not deleted."
  }
}

run "an_operator_of_the_same_account_or_of_any_role_is_refused" {
  command = plan
  variables { operator_role_arn = "arn:aws:iam::111122223333:role/ExampleRole" }
  expect_failures = [var.operator_role_arn]
}

run "a_wildcard_operator_is_refused" {
  command = plan
  variables { operator_role_arn = "arn:aws:iam::444455556666:role/*" }
  expect_failures = [var.operator_role_arn]
}

run "a_provider_in_another_region_is_refused" {
  command = plan
  variables {
    region          = "us-east-1"
    alarm_topic_arn = "arn:aws:sns:us-east-1:111122223333:example-alerts"
  }
  expect_failures = [aws_iam_role.function]
}

run "no_key_without_a_place_where_a_restore_runs" {
  command = plan
  variables { restores = null }
  expect_failures = [var.restores]
}

run "another_environments_restores_are_refused" {
  command = plan
  variables {
    restores = {
      cluster         = "family-prod-restores"
      vpc             = "vpc-0123456789abcdef0"
      subnets         = ["subnet-0123456789abcdef0"]
      security_groups = ["sg-0123456789abcdef0"]
      topic           = "family-stage-restore-uses"
      runner          = { family = "family-stage-restore-keys", role = "family-stage-restore-keys", containers = ["restore"] }
    }
  }
  expect_failures = [var.restores]
}

run "an_alarm_topic_elsewhere_is_refused" {
  command = plan
  variables { alarm_topic_arn = "arn:aws:sns:us-east-1:111122223333:example-alerts" }
  expect_failures = [var.alarm_topic_arn]
}
