# Mocked plans: no credentials, no network. test_weekly.py has what the script and the function do.
mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-west-1a", "us-west-1c"] }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::444455556666:role/example" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-west-1:444455556666:function:example" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-west-1:444455556666:rule/example" }
  }
  mock_resource "aws_ecs_cluster" {
    defaults = { arn = "arn:aws:ecs:us-west-1:444455556666:cluster/family-weekly-restore" }
  }
  mock_resource "aws_ecs_task_definition" {
    defaults = { arn = "arn:aws:ecs:us-west-1:444455556666:task-definition/family-weekly-restore:1" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = {
      arn            = "arn:aws:ecr:us-west-1:444455556666:repository/family-backup/dump"
      repository_url = "444455556666.dkr.ecr.us-west-1.amazonaws.com/family-backup/dump"
    }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-west-1:444455556666:log-group:example" }
  }
  mock_resource "aws_scheduler_schedule_group" {
    defaults = { arn = "arn:aws:scheduler:us-west-1:444455556666:schedule-group/family-weekly-restore" }
  }
  mock_resource "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::444455556666:oidc-provider/token.actions.githubusercontent.com" }
  }
}
mock_provider "github" {}
mock_provider "archive" {}

override_resource {
  target = aws_iam_role.execution
  values = { arn = "arn:aws:iam::444455556666:role/family-weekly-restore-execution" }
}
override_resource {
  target = aws_iam_role.task
  values = { arn = "arn:aws:iam::444455556666:role/family-weekly-restore" }
}

variables {
  region     = "us-west-1"
  account_id = "444455556666"
  copies = {
    primary_bucket  = "example-copies"
    primary_key_arn = "arn:aws:kms:us-west-1:444455556666:key/mrk-example"
  }
  alarm_topic_arn     = "arn:aws:sns:us-west-1:444455556666:example-alerts"
  release_environment = "family-prod-dump"
  disk_gib            = 80
}

run "the_task_reads_the_copies_and_changes_nothing" {
  command = apply
  assert {
    condition = jsonencode([for s in jsondecode(aws_iam_role_policy.task.policy).Statement : [s.Action, s.Resource]]) == jsonencode([
      ["s3:ListBucket", "arn:aws:s3:::example-copies"],
      ["s3:GetObject", "arn:aws:s3:::example-copies/dumps/*"],
      ["kms:Decrypt", "arn:aws:kms:us-west-1:444455556666:key/mrk-example"],
    ])
    error_message = "List and read the copies, with their key: nothing else."
  }
  assert {
    condition = jsonencode([for s in jsondecode(aws_iam_role_policy.task.policy).Statement : try(s.Condition, null)]) == jsonencode([
      { StringEquals = { "s3:prefix" = "dumps/" } },
      null,
      { StringEquals = { "kms:ViaService" = "s3.us-west-1.amazonaws.com" }, StringLike = { "kms:EncryptionContext:aws:s3:arn" = "arn:aws:s3:::example-copies/dumps/*" } },
    ])
    error_message = "The key opens the copies alone, through S3."
  }
}

run "the_program_starts_only_once_the_copy_is_there" {
  command = apply
  assert {
    condition = (
      jsondecode(aws_ecs_task_definition.this.container_definitions)[1].dependsOn[0].condition == "SUCCESS" &&
      jsondecode(aws_ecs_task_definition.this.container_definitions)[1].dependsOn[0].containerName == "fetch" &&
      jsondecode(aws_ecs_task_definition.this.container_definitions)[1].name == "restore" &&
      jsondecode(aws_ecs_task_definition.this.container_definitions)[1].essential &&
      !jsondecode(aws_ecs_task_definition.this.container_definitions)[0].essential
    )
    error_message = "First the copy, then the program, whose end is the task's."
  }
  assert {
    condition = (
      jsondecode(aws_ecs_task_definition.this.container_definitions)[1].user == "999:999" &&
      jsondecode(aws_ecs_task_definition.this.container_definitions)[1].image == "444455556666.dkr.ecr.us-west-1.amazonaws.com/family-backup/dump:current" &&
      can(regex("@sha256:[0-9a-f]{64}$", jsondecode(aws_ecs_task_definition.this.container_definitions)[0].image)) &&
      one(aws_ecs_task_definition.this.ephemeral_storage).size_in_gib == 80
    )
    error_message = "The program's newest image as its own user, a pinned one to fetch with, and room for both."
  }
}

run "nothing_comes_in" {
  command = apply
  assert {
    condition = (
      aws_vpc_security_group_egress_rule.https.from_port == 443 && aws_vpc_security_group_egress_rule.https.to_port == 443 &&
      one(one(aws_scheduler_schedule.this.target).ecs_parameters).network_configuration[0].security_groups == toset([aws_security_group.task.id])
    )
    error_message = "Out by https only."
  }
  assert {
    condition = jsonencode([for s in jsondecode(aws_vpc_endpoint.s3.policy).Statement : [s.Action, s.Resource]]) == jsonencode([
      ["s3:ListBucket", "arn:aws:s3:::example-copies"],
      ["s3:GetObject", "arn:aws:s3:::example-copies/dumps/*"],
      ["s3:GetObject", "arn:aws:s3:::prod-us-west-1-starport-layer-bucket/*"],
    ])
    error_message = "The way to S3 in this Region leads to the copies, for reading, and to the images."
  }
}

run "the_program_is_brought_by_one_workflow" {
  command = apply
  assert {
    condition = one(jsondecode(aws_iam_role.push[0].assume_role_policy).Statement).Condition.StringEquals == {
      "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
      "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-prod-dump"
      "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
      "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-dump-release.yml@refs/heads/main"
    }
    error_message = "The nightly copy's release workflow, on main, in its environment."
  }
  assert {
    condition     = jsonencode([for s in jsondecode(aws_iam_role_policy.push[0].policy).Statement : s.Resource]) == jsonencode(["*", "arn:aws:ecr:us-west-1:444455556666:repository/family-backup/dump"])
    error_message = "It publishes to the one repository."
  }
}

run "the_schedule_starts_this_task_and_the_alarm_waits_eight_days" {
  command = apply
  assert {
    condition = jsonencode([for s in jsondecode(aws_iam_role_policy.schedule.policy).Statement : [s.Action, s.Resource]]) == jsonencode([
      ["ecs:RunTask", "arn:aws:ecs:us-west-1:444455556666:task-definition/family-weekly-restore:*"],
      ["iam:PassRole", "arn:aws:iam::444455556666:role/family-weekly-restore-execution"],
      ["iam:PassRole", "arn:aws:iam::444455556666:role/family-weekly-restore"],
    ])
    error_message = "This task with its two roles."
  }
  assert {
    condition = (
      jsonencode([for s in jsondecode(aws_iam_role_policy.schedule.policy).Statement : s.Condition]) == jsonencode([
        { ArnEquals = { "ecs:cluster" = "arn:aws:ecs:us-west-1:444455556666:cluster/family-weekly-restore" } },
        { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } },
        { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } },
      ]) &&
      one(jsondecode(aws_iam_role.schedule.assume_role_policy).Statement).Condition.StringEquals["aws:SourceArn"] == "arn:aws:scheduler:us-west-1:444455556666:schedule-group/family-weekly-restore" &&
      aws_scheduler_schedule.this.schedule_expression == "cron(30 6 ? * SUN *)" && aws_scheduler_schedule.this.schedule_expression_timezone == "America/Los_Angeles"
    )
    error_message = "In its own cluster, by its own schedule, after Sunday's copy."
  }
  assert {
    condition = (
      jsondecode(aws_cloudwatch_event_rule.watch["ended"].event_pattern) == jsondecode(jsonencode({
        source = ["aws.ecs"], "detail-type" = ["ECS Task State Change"]
        detail = { clusterArn = ["arn:aws:ecs:us-west-1:444455556666:cluster/family-weekly-restore"], lastStatus = ["STOPPED"] }
      })) && aws_lambda_function.watch.environment[0].variables["TASK_DEFINITION"] == aws_ecs_task_definition.this.arn
    )
    error_message = "The function hears of each task that ends here, and knows the one that counts."
  }
  assert {
    condition = (
      aws_cloudwatch_metric_alarm.overdue.threshold == 8 * 24 && aws_cloudwatch_metric_alarm.overdue.treat_missing_data == "breaching" &&
      aws_cloudwatch_metric_alarm.overdue.dimensions["Task"] == "family-weekly-restore" && aws_cloudwatch_metric_alarm.overdue.metric_name == "HoursSinceWeeklyRestore"
    )
    error_message = "Eight days without a pass, or silence."
  }
}

run "not_before_the_store" {
  command = plan
  variables { copies = null }
  expect_failures = [var.copies]
}

run "not_before_the_program_has_a_way_here" {
  command = plan
  variables { release_environment = null }
  expect_failures = [var.program]
}

run "by_hand_it_is_productions_own_image_and_nobody_can_push_one_here" {
  command = apply
  variables {
    release_environment = null
    program = {
      repository_arn = "arn:aws:ecr:us-west-1:111122223333:repository/family-prod/dump"
      repository_url = "111122223333.dkr.ecr.us-west-1.amazonaws.com/family-prod/dump"
      digest         = "sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
    }
  }
  assert {
    condition = (
      jsondecode(aws_ecs_task_definition.this.container_definitions)[1].image == "111122223333.dkr.ecr.us-west-1.amazonaws.com/family-prod/dump@sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee" &&
      jsondecode(aws_iam_role_policy.execution.policy).Statement[1].Resource == "arn:aws:ecr:us-west-1:111122223333:repository/family-prod/dump"
    )
    error_message = "Pinned, and pulled from the one repository."
  }
  assert {
    condition     = length(aws_iam_role.push) == 0 && length(aws_iam_openid_connect_provider.github) == 0 && length(aws_ecr_repository.program) == 0 && length(github_actions_environment_variable.release) == 0
    error_message = "No role from outside, and no repository."
  }
}

run "never_by_a_tag_and_never_both_ways" {
  command = plan
  variables {
    program = {
      repository_arn = "arn:aws:ecr:us-west-1:111122223333:repository/family-prod/dump"
      repository_url = "111122223333.dkr.ecr.us-west-1.amazonaws.com/family-prod/dump"
      digest         = "current"
    }
  }
  expect_failures = [var.program]
}

run "it_finds_only_the_names_it_needs_once_that_is_on" {
  command = apply
  variables { names_only = true }
  assert {
    condition = aws_route53_resolver_firewall_domain_list.names["needed"].domains == toset([
      "example-copies.s3.us-west-1.amazonaws.com.", "api.ecr.us-west-1.amazonaws.com.", "444455556666.dkr.ecr.us-west-1.amazonaws.com.",
      "prod-us-west-1-starport-layer-bucket.s3.us-west-1.amazonaws.com.", "logs.us-west-1.amazonaws.com.", "public.ecr.aws.", "d5l0dvt14r5h8.cloudfront.net.",
    ]) && aws_route53_resolver_firewall_domain_list.names["all"].domains == toset(["*."])
    error_message = "The copies, the images and the log. No name with a star but the one that refuses."
  }
  assert {
    condition = (
      aws_route53_resolver_firewall_rule.needed[0].action == "ALLOW" && aws_route53_resolver_firewall_rule.all[0].action == "BLOCK" &&
      aws_route53_resolver_firewall_rule.needed[0].priority < aws_route53_resolver_firewall_rule.all[0].priority &&
      aws_route53_resolver_firewall_config.names[0].firewall_fail_open == "DISABLED" &&
      aws_route53_resolver_firewall_rule_group_association.names[0].vpc_id == aws_vpc.this.id &&
      aws_route53_resolver_query_log_config_association.names[0].resource_id == aws_vpc.this.id
    )
    error_message = "Everything else is refused, also when the check fails, and what was asked for is written down."
  }
}

run "the_names_have_a_switch_of_their_own" {
  command = plan
  assert {
    condition     = length(aws_route53_resolver_firewall_rule_group_association.names) == 0 && length(aws_route53_resolver_query_log_config.names) == 0
    error_message = "Off until one restore has passed without it."
  }
}
