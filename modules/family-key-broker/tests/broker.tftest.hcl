# Mocked plans: no credentials, no network. scripts/test-family-key-broker.py renders the same policies and
# checks who may do what; these check what the module creates and what it refuses to be given.
mock_provider "aws" {
  alias = "primary"
  override_data {
    target = data.aws_caller_identity.primary
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_region.primary
    values = { region = "us-west-1" }
  }
  override_resource {
    target = aws_kms_key.primary
    values = {
      arn    = "arn:aws:kms:us-west-1:111122223333:key/mrk-0123456789abcdef0123456789abcdef"
      key_id = "mrk-0123456789abcdef0123456789abcdef"
    }
  }
}

mock_provider "aws" {
  alias = "replica"
  override_data {
    target = data.aws_caller_identity.replica
    values = { account_id = "111122223333" }
  }
  override_data {
    target = data.aws_region.replica
    values = { region = "us-west-2" }
  }
  override_resource {
    target = aws_kms_replica_key.replica
    values = {
      arn    = "arn:aws:kms:us-west-2:111122223333:key/mrk-0123456789abcdef0123456789abcdef"
      key_id = "mrk-0123456789abcdef0123456789abcdef"
    }
  }
}

variables {
  name               = "family-prod"
  account_id         = "111122223333"
  primary_region     = "us-west-1"
  replica_region     = "us-west-2"
  key_admin_role_arn = "arn:aws:iam::111122223333:role/ExampleBootstrapRole"
  federation = {
    issuer_url = "https://identity.example.com/aws-federation"
    audience   = "family-prod-key-broker"
    subject    = "example-directory"
  }
  person_token_issuers = ["https://identity.example.com"]
  alarm_topic_arn      = "arn:aws:sns:us-west-1:111122223333:example-alerts"
}

run "production_has_a_primary_and_a_replica_never_deleted" {
  command = plan

  assert {
    condition = (
      aws_kms_key.primary.multi_region && aws_kms_key.primary.enable_key_rotation &&
      aws_kms_key.primary.deletion_window_in_days == 30 && aws_kms_key.primary.is_enabled &&
      !aws_kms_key.primary.bypass_policy_lockout_safety_check &&
      aws_kms_key.primary.key_usage == "ENCRYPT_DECRYPT" && aws_kms_key.primary.customer_master_key_spec == "SYMMETRIC_DEFAULT"
    )
    error_message = "The primary must be a symmetric multi-Region key with rotation, a 30-day window and the lockout check."
  }
  assert {
    condition = (
      length(aws_kms_replica_key.replica) == 1 && aws_kms_replica_key.replica[0].deletion_window_in_days == 30 &&
      aws_kms_replica_key.replica[0].enabled && !aws_kms_replica_key.replica[0].bypass_policy_lockout_safety_check &&
      aws_kms_replica_key.replica[0].policy == local.key_policies.replica
    )
    error_message = "Production needs its replica, enabled, with its own policy and a 30-day window."
  }
  assert {
    condition     = aws_kms_key.primary.policy == local.key_policies.primary && local.key_policies.primary != local.key_policies.replica
    error_message = "Each key gets its own written policy; only the primary may be replicated."
  }
  assert {
    condition     = aws_kms_alias.primary.name == "alias/family-prod-key-broker" && aws_kms_alias.replica[0].name == "alias/family-prod-key-broker"
    error_message = "Both keys carry the environment's alias."
  }
}

run "the_role_is_federated_to_the_one_issuer_and_kept_to_two_calls" {
  command = plan

  assert {
    condition = jsondecode(aws_iam_role.broker.assume_role_policy) == {
      Version = "2012-10-17"
      Statement = [{
        Sid       = "FederationIssuerOnly"
        Effect    = "Allow"
        Principal = { Federated = "arn:aws:iam::111122223333:oidc-provider/identity.example.com/aws-federation" }
        Action    = "sts:AssumeRoleWithWebIdentity"
        Condition = { StringEquals = {
          "identity.example.com/aws-federation:aud" = "family-prod-key-broker"
          "identity.example.com/aws-federation:sub" = "example-directory"
        } }
      }]
    }
    error_message = "The trust must name only the federation provider and pin aud and sub exactly."
  }
  assert {
    condition = (
      aws_iam_openid_connect_provider.federation.url == "https://identity.example.com/aws-federation" &&
      aws_iam_openid_connect_provider.federation.client_id_list == toset(["family-prod-key-broker"])
    )
    error_message = "The federation provider is the dedicated issuer with the one audience."
  }
  assert {
    condition     = aws_iam_role.broker.name == "family-prod-key-broker" && aws_iam_role.broker.max_session_duration == 3600
    error_message = "The broker role is named for its environment and its sessions last at most an hour."
  }
}

run "both_regions_alarm" {
  command = plan

  assert {
    condition = (
      aws_cloudwatch_event_rule.guard_primary[0].event_pattern == local.guard_event_pattern &&
      aws_cloudwatch_event_rule.guard_replica[0].event_pattern == local.guard_event_pattern &&
      contains(jsondecode(local.guard_event_pattern).detail.eventName, "ScheduleKeyDeletion") &&
      contains(jsondecode(local.guard_event_pattern).detail.eventName, "DisableKey") &&
      !can(jsondecode(local.guard_event_pattern).region)
    )
    error_message = "Both Regions watch deletion and disabling, and the primary rule takes forwarded events from any Region."
  }
  assert {
    condition     = aws_cloudwatch_event_target.guard_primary[0].arn == "arn:aws:sns:us-west-1:111122223333:example-alerts"
    error_message = "The primary rule pages through the alert topic."
  }
  assert {
    condition = (
      aws_cloudwatch_event_target.guard_replica[0].arn == "arn:aws:events:us-west-1:111122223333:event-bus/default" &&
      jsondecode(aws_iam_role.guard_forward[0].assume_role_policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == "arn:aws:events:us-west-2:111122223333:rule/family-prod-key-guard" &&
      jsondecode(aws_iam_role_policy.guard_forward[0].policy).Statement[0].Resource == "arn:aws:events:us-west-1:111122223333:event-bus/default"
    )
    error_message = "The replica's rule forwards to the primary Region's default bus through a role only that rule may use."
  }
}

run "staging_is_one_key_and_never_replicated" {
  command = plan

  variables {
    name            = "family-stage"
    replica_region  = null
    alarm_topic_arn = null
    federation = {
      issuer_url = "https://identity-stage.example.com/aws-federation"
      audience   = "family-stage-key-broker"
      subject    = "example-directory"
    }
    person_token_issuers = []
  }

  assert {
    condition = (
      aws_kms_key.primary.multi_region && length(aws_kms_replica_key.replica) == 0 &&
      length(aws_cloudwatch_event_rule.guard_primary) == 0 && length(aws_cloudwatch_event_rule.guard_replica) == 0 &&
      length(aws_iam_role.guard_forward) == 0 && aws_iam_role.broker.name == "family-stage-key-broker"
    )
    error_message = "Staging is a primary key alone, with its own role and no alarm."
  }
  assert {
    condition = alltrue([for s in jsondecode(local.key_policies.primary).Statement :
    s.Sid != "ReplicateOnlyToTheRecoveryRegion" && (s.Sid != "NoReplicaOutsideTheRecoveryRegion" || !can(s.Condition))])
    error_message = "Without a recovery Region, nobody may replicate the key."
  }
}

run "the_federation_issuer_is_never_a_person_token_issuer" {
  command = plan
  variables {
    person_token_issuers = ["https://identity.example.com/aws-federation/"]
  }
  expect_failures = [var.person_token_issuers]
}

run "the_issuer_is_plain_https" {
  command = plan
  variables {
    federation = {
      issuer_url = "https://identity.example.com/aws-federation/"
      audience   = "family-prod-key-broker"
      subject    = "example-directory"
    }
  }
  expect_failures = [var.federation]
}

run "the_issuer_is_never_plain_http" {
  command = plan
  variables {
    federation = {
      issuer_url = "http://identity.example.com/aws-federation"
      audience   = "family-prod-key-broker"
      subject    = "example-directory"
    }
  }
  expect_failures = [var.federation]
}

run "audience_and_subject_are_exact" {
  command = plan
  variables {
    federation = {
      issuer_url = "https://identity.example.com/aws-federation"
      audience   = "family-prod-*"
      subject    = "example-directory"
    }
  }
  expect_failures = [var.federation]
}

run "the_administering_role_is_in_this_account" {
  command = plan
  variables {
    key_admin_role_arn = "arn:aws:iam::444455556666:role/ExampleBootstrapRole"
  }
  expect_failures = [var.key_admin_role_arn]
}

run "a_replica_needs_the_alarm" {
  command = plan
  variables {
    alarm_topic_arn = null
  }
  expect_failures = [var.alarm_topic_arn]
}

run "the_alarm_topic_is_in_the_primary_region_of_this_account" {
  command = plan
  variables {
    alarm_topic_arn = "arn:aws:sns:us-west-2:111122223333:example-alerts"
  }
  expect_failures = [var.alarm_topic_arn]
}

run "the_replica_is_in_another_region" {
  command = plan
  variables {
    replica_region = "us-west-1"
  }
  expect_failures = [var.replica_region]
}

run "only_the_two_family_environments" {
  command = plan
  variables {
    name = "family-drill"
  }
  expect_failures = [var.name]
}

run "the_context_is_never_open" {
  command = plan
  variables {
    encryption_context = { key = "dolphin-identity", value_patterns = ["*"] }
  }
  expect_failures = [var.encryption_context]
}

run "a_provider_in_another_account_is_refused" {
  command = plan
  override_data {
    target = data.aws_caller_identity.primary
    values = { account_id = "999988887777" }
  }
  expect_failures = [aws_iam_openid_connect_provider.federation]
}

run "a_replica_provider_in_the_wrong_region_is_refused" {
  command = plan
  override_data {
    target = data.aws_region.replica
    values = { region = "us-east-1" }
  }
  expect_failures = [aws_kms_replica_key.replica]
}
