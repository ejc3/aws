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
  practised         = true
  owner_mail        = "example@example.invalid"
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
      { for k, r in aws_iam_role.taken : k => r.assume_role_policy } == { restore = local.restore_trust, practice = local.restore_trust, operator = local.person_trust, key_end = local.person_trust } &&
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
      toset(keys(aws_lambda_function.function)) == toset(["approver", "handout", "check", "phone"]) &&
      alltrue([for name, f in aws_lambda_function.function : f.handler == "${name}.handler" && f.publish != true]) &&
      !contains(keys(local.function.approver.settings), "RESTORE_ROLE") && keys(local.sessions) == ["practice", "trial"] && local.programs.runner.purposes == ["practice", "trial"]
    )
    error_message = "Four functions, the one that approves without the restore's role, and a session for practice and one for a trial."
  }
  assert {
    condition = (
      toset([for a in aws_cloudwatch_metric_alarm.refused : a.alarm_name]) == toset(["family-stage-recovery-approver-refused", "family-stage-recovery-handout-refused", "family-stage-recovery-phone-failed"]) && aws_cloudwatch_metric_alarm.check_silent.treat_missing_data == "breaching" &&
      alltrue([for a in concat(values(aws_cloudwatch_metric_alarm.refused), values(aws_cloudwatch_metric_alarm.check), [aws_cloudwatch_metric_alarm.check_silent]) : a.actions_enabled != false && a.alarm_actions == toset([var.alarm_topic_arn])])
    )
    error_message = "A refused try, a finding of the hourly look and its silence each tell the owner."
  }
}

run "practice_has_a_key_and_a_place_of_its_own" {
  command = plan
  assert {
    condition = (
      aws_kms_key.practice.customer_master_key_spec == aws_kms_key.recovery.customer_master_key_spec && aws_iam_role.taken["practice"].assume_role_policy == local.restore_trust &&
      aws_s3_bucket.practice.bucket == "family-stage-recovery-practice-111122223333" && aws_s3_bucket_public_access_block.practice.block_public_policy &&
      local.settings.ENVIRONMENT == "stage" && local.function.handout.settings.PRACTICE_ROLE == local.role_arns.practice
    )
    error_message = "Practice opens made-up copies, with a role that only the hand-out takes."
  }
}

run "the_codes_go_to_the_phone_by_a_function_and_a_secret_of_their_own" {
  command = plan
  assert {
    condition = (
      aws_sns_topic_subscription.phone.topic_arn == "arn:aws:sns:us-west-1:111122223333:family-stage-restore-uses" && aws_sns_topic_subscription.phone.protocol == "lambda" &&
      aws_lambda_permission.phone.source_arn == aws_sns_topic_subscription.phone.topic_arn && aws_secretsmanager_secret.phone.name == "family-stage-recovery/telegram" &&
      aws_secretsmanager_secret_policy.phone.policy == local.secret_policy && aws_iam_role_policy.all["phone"].policy == local.phone_policy
    )
    error_message = "Only the restores' topic calls it, and only it reads the bot."
  }
}

run "no_rules_before_practice" {
  command = plan
  variables { practised = false }
  expect_failures = [aws_organizations_policy_attachment.rule]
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

run "the_code_goes_by_message_unless_a_clean_device_was_said" {
  command = plan
  variables { people = ["arn:aws:iam::111122223333:user/family-stage-owner"] }
  assert {
    condition     = local.function.approver.settings.CODE_TO == "message"
    error_message = "A person alone isn't enough: a program may see that window."
  }
}

run "then_the_window_shows_it" {
  command = plan
  variables {
    people         = ["arn:aws:iam::111122223333:user/family-stage-owner"]
    code_in_window = true
  }
  assert {
    condition     = local.function.approver.settings.CODE_TO == "person" && output.recovery_key.code_to == "person"
    error_message = "And the check is told so."
  }
}

run "never_to_a_machine" {
  command = plan
  variables { code_in_window = true }
  expect_failures = [var.code_in_window]
}

run "by_itself_everything_is_as_designed" {
  command = plan
  variables { people = ["arn:aws:iam::111122223333:user/family-stage-owner"] }
  assert {
    condition = (
      output.recovery_key.trial_waits == "86400" && length(output.recovery_key.loosened) == 0 && output.recovery_key.by_hand_until == null &&
      local.function.approver.settings.TRIAL_WAITS == "86400" && local.function.handout.settings.TRIAL_WAITS == "86400" && aws_iam_role.taken["restore"].assume_role_policy == local.restore_trust
    )
    error_message = "A trial waits a day, nothing is loosened, and only the hand-out gives the restore's role."
  }
}

run "in_the_test_phase_staging_shows_a_machine_the_code_and_says_what_is_loose" {
  command = plan
  variables { test_phase = { machine_approves = true, trial_waits_hours = 0, machine_sees_codes = true, also = ["example"] } }
  assert {
    condition = (
      local.function.approver.settings.CODE_TO == "machine" && !contains(keys(local.function.handout.settings), "CODE_TO") && local.function.handout.settings.TRIAL_WAITS == "0" &&
      join("; ", output.recovery_key.loosened) == "a machine approves and starts a restore; a trial doesn't wait a day; a machine sees the codes; example"
    )
    error_message = "Each of them stands in what the release reads."
  }
}

run "once_a_person_approves_no_machine_sees_a_code" {
  command = plan
  variables {
    people     = ["arn:aws:iam::111122223333:user/family-stage-owner"]
    test_phase = { machine_approves = true, trial_waits_hours = 24, machine_sees_codes = true, also = [] }
  }
  assert {
    condition     = local.function.approver.settings.CODE_TO == "message" && length(output.recovery_key.loosened) == 0
    error_message = "The owner's own sign-in ends it, whatever else is still set."
  }
}

run "a_trial_waits_a_day_or_not_at_all" {
  command = plan
  variables { test_phase = { machine_approves = true, trial_waits_hours = 1, machine_sees_codes = false, also = [] } }
  expect_failures = [var.test_phase]
}

run "a_copy_opened_by_hand_changes_one_role" {
  command = plan
  variables {
    rules_on = false
    by_hand  = { until = "2026-12-29T20:00:00Z", open = true }
  }
  assert {
    condition = (
      aws_iam_role.taken["restore"].assume_role_policy == local.opened_trust && local.opened_trust != local.restore_trust && output.recovery_key.by_hand_until == "2026-12-29T20:00:00Z" &&
      aws_iam_role.taken["practice"].assume_role_policy == local.restore_trust && aws_kms_key.recovery.policy == local.key_policy
    )
    error_message = "The restore's role alone can be taken from the administration machine as well, and the key's policy stays."
  }
}

run "once_its_time_is_over_the_way_in_is_gone" {
  command = plan
  variables {
    rules_on = false
    by_hand  = { until = "2026-12-29T20:00:00Z", open = false }
  }
  assert {
    condition     = aws_iam_role.taken["restore"].assume_role_policy == local.restore_trust && local.over[0].Effect == "Deny" && local.over[0].Action == "*" && output.recovery_key.by_hand_until == null
    error_message = "And whoever still holds a session can do nothing."
  }
}

run "never_by_hand_while_the_rules_are_on" {
  command = plan
  variables { by_hand = { until = "2026-12-29T20:00:00Z", open = true } }
  expect_failures = [var.by_hand]
}

run "outside_staging_never_a_machine" {
  command = plan
  variables {
    name   = "family-prod"
    people = []
    copies = { bucket = "family-prod-key-copies-111122223333", log_group = "/family/family-prod-key-copies" }
    restores = {
      cluster         = "family-prod-restores"
      vpc             = "vpc-0123456789abcdef0"
      subnets         = ["subnet-0123456789abcdef0"]
      security_groups = ["sg-0123456789abcdef0"]
      topic           = "family-prod-restore-uses"
      runner          = { family = "family-prod-restore-keys", role = "family-prod-restore-keys", containers = ["restore"] }
    }
  }
  expect_failures = [var.people]
}
