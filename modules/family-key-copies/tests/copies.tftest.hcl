# Mocked plans: no credentials, no network. scripts/test-family-key-copies.py renders the same policies and checks who may do
# what; these check what the module creates and what it refuses to be given.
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
  name           = "family-stage"
  account_id     = "111122223333"
  region         = "us-west-1"
  admin_role_arn = "arn:aws:iam::111122223333:role/ExampleBootstrapRole"
  federation = {
    oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/identity.example.com/aws-federation"
    audience          = "sts.amazonaws.com"
    subject           = "example-directory:copier"
  }
  alarm_topic_arn = "arn:aws:sns:us-west-1:111122223333:family-alerts"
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
      aws_s3_bucket_policy.copies.policy == local.bucket_policy && aws_iam_role.copier[0].assume_role_policy == local.copier_trust &&
      aws_iam_role_policy.copier[0].policy == local.copier_policy && aws_organizations_policy.guard.content == local.guard_policy &&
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
  variables {
    region          = "us-east-1"
    alarm_topic_arn = "arn:aws:sns:us-east-1:111122223333:family-alerts"
  }
  expect_failures = [aws_s3_bucket.copies]
}

run "two_functions_with_two_roles_end_the_copies_and_look" {
  command = plan
  assert {
    condition = (
      { for k, r in aws_cloudwatch_event_rule.function : k => r.schedule_expression } == { purge = "cron(20 0/6 * * ? *)", watch = "cron(50 * * * ? *)" } &&
      alltrue([for k, f in aws_lambda_function.function : f.function_name == "family-stage-key-copies-${k}" && f.handler == "${k}.handler"]) &&
      alltrue([for k, r in aws_iam_role.function : r.name == "family-stage-key-copies-${k}"]) &&
      alltrue([for k, p in aws_iam_role_policy.function : p.policy == local.function_role_policies[k]])
    )
    error_message = "The purge and the watcher each run on a schedule, as their own role."
  }
  assert {
    condition = (
      aws_s3_bucket_inventory.copies.included_object_versions == "All" && one(aws_s3_bucket_inventory.copies.schedule).frequency == "Daily" &&
      aws_s3_bucket_inventory.copies.name == "all" && aws_s3_bucket.inventory.bucket != aws_s3_bucket.copies.bucket &&
      one(one(aws_s3_bucket_lifecycle_configuration.inventory.rule).expiration).days == 8
    )
    error_message = "S3 lists every version once a day, into another bucket, and that list ends."
  }
}

run "every_alarm_is_there_and_says_nothing_until_armed" {
  command = plan
  assert {
    condition = toset(concat([aws_cloudwatch_metric_alarm.quiet.alarm_name],
      [for a in merge(aws_cloudwatch_metric_alarm.service, aws_cloudwatch_metric_alarm.watch) : a.alarm_name], [for a in aws_cloudwatch_metric_alarm.silence : a.alarm_name])) == toset([
      for n in ["quiet", "deletion-late", "wipe-owed", "lock-faults", "key-waits", "not-copied", "overdue", "deletion-late-seen", "no-daily-set", "lifecycle", "purge-silent", "watch-silent"] :
      "family-stage-key-copies-${n}"
    ])
    error_message = "The design's alarms, by the names that modules/family-alerts words."
  }
  assert {
    condition = alltrue([for a in concat([aws_cloudwatch_metric_alarm.quiet], values(aws_cloudwatch_metric_alarm.service), values(aws_cloudwatch_metric_alarm.watch), values(aws_cloudwatch_metric_alarm.silence)) :
      !a.actions_enabled && toset(a.alarm_actions) == toset([var.alarm_topic_arn])
    ])
    error_message = "They all go to the one topic, once armed."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.quiet.period * aws_cloudwatch_metric_alarm.quiet.evaluation_periods == 900 && aws_cloudwatch_metric_alarm.quiet.treat_missing_data == "breaching" &&
      alltrue([for a in aws_cloudwatch_metric_alarm.silence : a.treat_missing_data == "breaching"]) &&
      { for k, a in merge(aws_cloudwatch_metric_alarm.service, aws_cloudwatch_metric_alarm.watch) : k => a.threshold } == {
        deletion-late = 3600, wipe-owed = 3600, lock-faults = 0, key-waits = 600, not-copied = 600, overdue = 0, deletion-late-seen = 0, no-daily-set = 26, lifecycle = 0
      }
    )
    error_message = "Silence is an alarm, and the limits are the design's."
  }
}

run "armed_they_speak" {
  command = plan
  variables { armed = true }
  assert {
    condition     = aws_cloudwatch_metric_alarm.quiet.actions_enabled && aws_cloudwatch_metric_alarm.watch["overdue"].actions_enabled
    error_message = "Armed, the alarms tell the owner."
  }
}

run "a_topic_of_another_account_is_refused" {
  command = plan
  variables { alarm_topic_arn = "arn:aws:sns:us-west-1:444455556666:family-alerts" }
  expect_failures = [var.alarm_topic_arn]
}

run "no_topic_no_copies" {
  command = plan
  variables { alarm_topic_arn = null }
  expect_failures = [var.alarm_topic_arn]
}

run "the_store_and_its_watch_stand_before_the_service_can_sign_in" {
  command = plan
  variables { federation = null }
  assert {
    condition = (
      length(aws_iam_role.copier) == 0 && length(aws_iam_role_policy.copier) == 0 && output.copies.role_arn == null &&
      aws_s3_bucket.copies.object_lock_enabled && aws_organizations_policy.guard.content == local.guard_policy && strcontains(local.guard_policy, "role/family-stage-key-copies-copier")
    )
    error_message = "Nobody can write a copy, and the rules already name the one role that will."
  }
}

run "no_alarm_about_a_missing_copy_before_one_can_come" {
  command = plan
  variables {
    federation = null
    armed      = true
  }
  expect_failures = [var.armed]
}
