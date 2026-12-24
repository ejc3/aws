# Mocked plans: no credentials, no network. test_image.py has what the function does.
mock_provider "aws" {}
mock_provider "aws" { alias = "stage" }
mock_provider "github" {}
mock_provider "archive" {}

override_resource {
  target = aws_iam_role.attest
  values = { arn = "arn:aws:iam::111122223333:role/family-prod-dump-stage-attest", id = "family-prod-dump-stage-attest" }
}
override_resource {
  target = aws_iam_role.image
  values = { arn = "arn:aws:iam::111122223333:role/family-prod-dump-image", id = "family-prod-dump-image" }
}
override_resource {
  target = aws_cloudwatch_event_rule.look
  values = { arn = "arn:aws:events:us-west-1:111122223333:rule/family-prod-dump-image-look" }
}
override_resource {
  target = aws_iam_role.release
  values = { arn = "arn:aws:iam::111122223333:role/family-prod-dump-ci", id = "family-prod-dump-ci" }
}
override_resource {
  target = aws_dynamodb_table.journal
  values = { arn = "arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-dump-image" }
}
override_resource {
  target = aws_cloudwatch_log_group.image
  values = { arn = "arn:aws:logs:us-west-1:111122223333:log-group:/aws/lambda/family-prod-dump-image" }
}
override_resource {
  target = aws_lambda_function.image
  values = { arn = "arn:aws:lambda:us-west-1:111122223333:function:family-prod-dump-image" }
}

variables {
  region             = "us-west-1"
  account_id         = "111122223333"
  staging_account_id = "444455556666"
  release = {
    oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/token.actions.githubusercontent.com"
    proof_table_arn   = "arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-stage-tested"
    proof_table       = "family-prod-api-stage-tested"
  }
  staging_oidc_arn = "arn:aws:iam::444455556666:oidc-provider/token.actions.githubusercontent.com"
  writer_role_arn  = "arn:aws:iam::111122223333:role/family-prod-dump"
  alarm_topic_arn  = "arn:aws:sns:us-west-1:111122223333:example-alerts"
}

run "the_function_touches_the_one_schedule_and_the_one_task" {
  command = apply
  assert {
    condition = { for s in jsondecode(aws_iam_role_policy.image.policy).Statement : join(",", flatten([s.Action])) => s.Resource... } == {
      "logs:CreateLogStream,logs:PutLogEvents"         = ["arn:aws:logs:us-west-1:111122223333:log-group:/aws/lambda/family-prod-dump-image:*"]
      "dynamodb:GetItem"                               = ["arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-stage-tested"]
      "dynamodb:GetItem,dynamodb:PutItem"              = ["arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-dump-image"]
      "ecr:BatchGetImage"                              = ["arn:aws:ecr:us-west-1:111122223333:repository/family-prod/dump"]
      "scheduler:GetSchedule,scheduler:UpdateSchedule" = ["arn:aws:scheduler:us-west-1:111122223333:schedule/family-prod-dump/family-prod-dump"]
      "ecs:DescribeTaskDefinition"                     = ["*"]
      "ecs:RegisterTaskDefinition"                     = ["arn:aws:ecs:us-west-1:111122223333:task-definition/family-prod-dump:*"]
      "ecs:TagResource"                                = ["arn:aws:ecs:us-west-1:111122223333:task-definition/family-prod-dump:*"]
      "ecs:RunTask"                                    = ["arn:aws:ecs:us-west-1:111122223333:task-definition/family-prod-dump:*"]
      "ecs:DescribeTasks"                              = ["arn:aws:ecs:us-west-1:111122223333:task/family-prod/*"]
      "iam:PassRole" = [
        "arn:aws:iam::111122223333:role/family-prod-dump",
        "arn:aws:iam::111122223333:role/family-prod-dump-execution",
        "arn:aws:iam::111122223333:role/family-prod-dump-schedule",
      ]
    }
    error_message = "The function reads the proofs and its own notes, and changes the copy's own task and schedule, nothing of the API's."
  }
  assert {
    condition = jsonencode({ for s in jsondecode(aws_iam_role_policy.image.policy).Statement : join(",", flatten([s.Action, s.Action == "iam:PassRole" ? flatten([s.Resource]) : []])) => s.Condition if can(s.Condition) }) == jsonencode({
      "ecs:DescribeTaskDefinition" = { StringEquals = { "aws:RequestedRegion" = "us-west-1" } }
      "ecs:DescribeTasks"          = { ArnEquals = { "ecs:cluster" = "arn:aws:ecs:us-west-1:111122223333:cluster/family-prod" } }
      "ecs:RegisterTaskDefinition" = {
        "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FamilyCommit", "ReleaseBroker"] }
        StringEquals                = { "aws:RequestTag/ReleaseBroker" = "family-prod-dump-image" }
      }
      "ecs:RunTask" = {
        ArnEquals            = { "ecs:cluster" = "arn:aws:ecs:us-west-1:111122223333:cluster/family-prod" }
        StringEqualsIfExists = { "ecs:enable-execute-command" = "false" }
      }
      "ecs:TagResource" = {
        "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FamilyCommit", "ReleaseBroker"] }
        StringEquals                = { "ecs:CreateAction" = "RegisterTaskDefinition" }
      }
      "iam:PassRole,arn:aws:iam::111122223333:role/family-prod-dump"           = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      "iam:PassRole,arn:aws:iam::111122223333:role/family-prod-dump-execution" = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      "iam:PassRole,arn:aws:iam::111122223333:role/family-prod-dump-schedule"  = { StringEquals = { "iam:PassedToService" = "scheduler.amazonaws.com" } }
    })
    error_message = "Each right has its bounds: Family's cluster, no way in, the two tags, and each role to its own service."
  }
  assert {
    condition     = aws_lambda_function.image.reserved_concurrent_executions == 1 && aws_dynamodb_table.journal.deletion_protection_enabled
    error_message = "One at a time, and what it remembers stays."
  }
}

run "a_proof_is_written_by_its_own_job_in_an_entry_of_its_own" {
  command = apply
  assert {
    condition = one(jsondecode(aws_iam_role.attest.assume_role_policy).Statement).Condition.StringEquals == {
      "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
      "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-dump-proof"
      "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
      "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-dump-image.yml@refs/heads/main"
    } && one(jsondecode(aws_iam_role.attest.assume_role_policy).Statement).Principal.Federated == var.release.oidc_provider_arn
    error_message = "Only the image's own workflow, on main, in the environment for this proof."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.attest.policy).Statement == jsondecode(jsonencode([{
      Effect = "Allow", Action = "dynamodb:PutItem", Resource = "arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-stage-tested"
      Condition = {
        "ForAllValues:StringEquals" = { "dynamodb:Attributes" = ["commit", "digest", "stage_run_id"] }
        "ForAllValues:StringLike"   = { "dynamodb:LeadingKeys" = ["dump/*"] }
        Null                        = { "dynamodb:LeadingKeys" = "false" }
        StringEqualsIfExists        = { "dynamodb:ReturnValues" = "NONE" }
      }
    }]))
    error_message = "It writes the copy's entries and never one of the API's."
  }
  assert {
    condition = (
      { for k, p in github_repository_environment_deployment_policy.main_only : k => p.branch_pattern } == { family-dump-image = "main", family-dump-proof = "main", family-prod-dump = "main" } &&
      { for k, v in github_actions_environment_variable.job : k => v.environment } == {
        FAMILY_DUMP_ATTEST_ROLE_ARN     = "family-dump-proof"
        FAMILY_DUMP_PUSH_ROLE_ARN       = "family-dump-image"
        FAMILY_PROD_DUMP_LAMBDA         = "family-prod-dump"
        FAMILY_PROD_DUMP_ROLE_ARN       = "family-prod-dump"
        FAMILY_PROD_STAGE_PROOF_TABLE   = "family-prod-dump"
        FAMILY_STAGE_DUMP_PULL_ROLE_ARN = "family-prod-dump"
        FAMILY_STAGE_PROOF_TABLE        = "family-dump-proof"
      }
    )
    error_message = "main alone, and each job finds its own role."
  }
}

run "each_job_has_a_role_of_its_own_and_does_its_own_part" {
  command = apply
  assert {
    condition = jsonencode({
      for name, role in { push = aws_iam_role.push, attest = aws_iam_role.attest, stage_pull = aws_iam_role.stage_pull, release = aws_iam_role.release } :
      name => [
        trimprefix(one(jsondecode(role.assume_role_policy).Statement).Condition.StringEquals["token.actions.githubusercontent.com:sub"], "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:"),
        one(jsondecode(role.assume_role_policy).Statement).Condition.StringEquals["token.actions.githubusercontent.com:job_workflow_ref"],
        one(jsondecode(role.assume_role_policy).Statement).Condition.StringEquals["token.actions.githubusercontent.com:ref"],
        one(jsondecode(role.assume_role_policy).Statement).Principal.Federated,
      ]
      }) == jsonencode({
      push       = ["family-dump-image", "dolphin-labs-hq/dolphin-labs/.github/workflows/family-dump-image.yml@refs/heads/main", "refs/heads/main", var.staging_oidc_arn]
      attest     = ["family-dump-proof", "dolphin-labs-hq/dolphin-labs/.github/workflows/family-dump-image.yml@refs/heads/main", "refs/heads/main", var.release.oidc_provider_arn]
      stage_pull = ["family-prod-dump", "dolphin-labs-hq/dolphin-labs/.github/workflows/family-dump-release.yml@refs/heads/main", "refs/heads/main", var.staging_oidc_arn]
      release    = ["family-prod-dump", "dolphin-labs-hq/dolphin-labs/.github/workflows/family-dump-release.yml@refs/heads/main", "refs/heads/main", var.release.oidc_provider_arn]
    })
    error_message = "One workflow, on main, in one environment, for each role."
  }
  assert {
    condition = jsonencode({
      for name, policy in { push = aws_iam_role_policy.push, stage_pull = aws_iam_role_policy.stage_pull, release = aws_iam_role_policy.release } :
      name => { for s in jsondecode(policy.policy).Statement : s.Resource => sort(flatten([s.Action])) }
      }) == jsonencode({
      push = {
        "*"                                                         = ["ecr:GetAuthorizationToken"]
        "arn:aws:ecr:us-west-1:444455556666:repository/family/dump" = sort(local.publish)
      }
      stage_pull = {
        "*"                                                         = ["ecr:GetAuthorizationToken"]
        "arn:aws:ecr:us-west-1:444455556666:repository/family/dump" = ["ecr:BatchGetImage", "ecr:DescribeImages", "ecr:GetDownloadUrlForLayer"]
      }
      release = {
        "*"                                                                          = ["ecr:GetAuthorizationToken"]
        "arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-stage-tested" = ["dynamodb:GetItem"]
        "arn:aws:ecr:us-west-1:111122223333:repository/family-prod/dump"             = sort(local.publish)
        "arn:aws:lambda:us-west-1:111122223333:function:family-prod-dump-image"      = ["lambda:InvokeFunction"]
      }
    })
    error_message = "Staging publishes, production's job reads it there, writes it here and asks the function."
  }
  assert {
    condition     = [for s in jsondecode(aws_iam_role_policy.release.policy).Statement : s.Condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"][0] if s.Action == "dynamodb:GetItem"] == ["dump/*"]
    error_message = "The workflow reads the copy's own proofs."
  }
}

run "not_before_the_release_controls" {
  command = plan
  variables { release = null }
  expect_failures = [var.release]
}

run "not_before_the_store_for_the_copies" {
  command = plan
  variables { writer_role_arn = null }
  expect_failures = [var.writer_role_arn]
}

run "a_schedule_that_strayed_is_told" {
  command = apply
  assert {
    condition = (
      aws_cloudwatch_event_target.look.input == jsonencode({ action = "look" }) && aws_cloudwatch_event_rule.look.schedule_expression == "rate(12 hours)" &&
      aws_cloudwatch_metric_alarm.strayed.metric_name == "ScheduleStrayed" && aws_cloudwatch_metric_alarm.strayed.dimensions["Schedule"] == "family-prod-dump" &&
      aws_cloudwatch_metric_alarm.strayed.treat_missing_data == "breaching" && aws_cloudwatch_metric_alarm.strayed.alarm_actions == toset([var.alarm_topic_arn])
    )
    error_message = "Twice a day, and silence for a day is told as well."
  }
}

run "not_before_there_is_somebody_to_tell" {
  command = plan
  variables { alarm_topic_arn = null }
  expect_failures = [var.alarm_topic_arn]
}
