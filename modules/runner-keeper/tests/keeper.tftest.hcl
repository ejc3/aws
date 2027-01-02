# Mocked plans: no credentials, no network. What "off" leaves, what each role may do, and what the module refuses to start.
# scripts/test-runner-keeper.py runs the desk and the start command.
mock_provider "aws" {
  override_data {
    target = data.aws_region.desk
    values = { region = "us-west-1" }
  }
}

mock_provider "aws" {
  alias = "home"
  override_data {
    target = data.aws_region.home
    values = { region = "us-east-2" }
  }
}

mock_provider "random" {}

override_resource {
  target = aws_dynamodb_table.record
  values = { arn = "arn:aws:dynamodb:us-east-2:111122223333:table/runner-keeper" }
}
override_resource {
  target = aws_lambda_function.desk
  values = { arn = "arn:aws:lambda:us-west-1:111122223333:function:runner-keeper-desk" }
}
override_resource {
  target = aws_ecr_repository.keeper
  values = {
    arn            = "arn:aws:ecr:us-east-2:111122223333:repository/runner-keeper"
    repository_url = "registry.example.com/runner-keeper"
  }
}
override_resource {
  target = aws_ssm_parameter.record_key
  values = { arn = "arn:aws:ssm:us-east-2:111122223333:parameter/runner-keeper/record-key" }
}
override_resource {
  target = aws_cloudwatch_log_group.keeper
  values = { arn = "arn:aws:logs:us-west-1:111122223333:log-group:/runner-keeper/keeper" }
}
override_resource {
  target = aws_cloudwatch_log_group.desk
  values = { arn = "arn:aws:logs:us-west-1:111122223333:log-group:/aws/lambda/runner-keeper-desk" }
}
override_resource {
  target = aws_iam_role.keeper
  values = { arn = "arn:aws:iam::111122223333:role/runner-keeper" }
}
override_resource {
  target = aws_iam_role.start
  values = { arn = "arn:aws:iam::111122223333:role/runner-keeper-start" }
}
override_resource {
  target = aws_iam_role.desk
  values = { arn = "arn:aws:iam::111122223333:role/runner-keeper-desk" }
}
override_resource {
  target = aws_lambda_alias.watch
  values = { arn = "arn:aws:lambda:us-west-1:111122223333:function:runner-keeper-desk:watch" }
}
override_resource {
  target = aws_cloudwatch_event_rule.watch
  values = { arn = "arn:aws:events:us-west-1:111122223333:rule/runner-keeper-watch" }
}
override_resource {
  target = aws_ecs_task_definition.keeper
  values = { arn = "arn:aws:ecs:us-east-2:111122223333:task-definition/runner-keeper:1" }
}

variables {
  enabled = true
  keeper = {
    image          = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
    runner_version = "2.999.0"
    machines       = ["example-machine"]
    ask            = ["example-ask", "{id}"]
    end            = ["example-end", "{id}"]
  }
  account_id    = "111122223333"
  vpc_id        = "vpc-example"
  subnet_ids    = ["subnet-example-a", "subnet-example-b"]
  alarm_actions = ["arn:aws:sns:us-west-1:111122223333:example"]
  app_secret    = { name = "example", arn = "arn:aws:secretsmanager:us-west-1:111122223333:secret:example" }
  desk_env      = { EXAMPLE = "1" }
  desk_zip      = { path = "example.zip", hash = "example" }
  image_writer = {
    provider_arn = "arn:aws:iam::111122223333:oidc-provider/token.actions.githubusercontent.com"
    sub          = "repo:example-org/example:ref:refs/heads/main"
    workflow     = "example-org/example/.github/workflows/image.yml@refs/heads/main"
  }
}

run "off_runs_nothing_and_rings_nothing" {
  command = plan
  variables {
    enabled = false
    keeper  = { image = "", runner_version = "", machines = [], ask = [], end = [] }
  }
  assert {
    condition = alltrue([for made in [
      aws_ecs_service.keeper, aws_ecs_task_definition.keeper, aws_cloudwatch_event_rule.watch, aws_cloudwatch_event_target.watch,
      aws_lambda_alias.watch, aws_lambda_permission.watch, aws_cloudwatch_metric_alarm.watch
    ] : length(made) == 0]) && length(aws_cloudwatch_metric_alarm.keeper) == 0 && length(aws_cloudwatch_log_metric_filter.word) == 0
    error_message = "Off means no keeper, no round of the watch and no alarm."
  }
}

run "on" {
  command = apply

  assert {
    condition = (aws_ecs_service.keeper[0].desired_count == 2 &&
      [for p in aws_ecs_service.keeper[0].capacity_provider_strategy : p.capacity_provider] == ["FARGATE_SPOT"] &&
    length(aws_cloudwatch_metric_alarm.keeper) == 8)
    error_message = "Two keepers, both on Spot, and every alarm."
  }

  assert {
    condition     = !aws_dynamodb_table.record.point_in_time_recovery[0].enabled && aws_dynamodb_table.record.ttl[0].attribute_name == "expires"
    error_message = "The record has no backups: a table put back would bring ended jobs back."
  }

  # The watch's own rounds: a registration must not stand in for one, and silence rings.
  assert {
    condition = (aws_cloudwatch_event_target.watch[0].arn == aws_lambda_alias.watch[0].arn &&
      aws_cloudwatch_metric_alarm.watch[0].treat_missing_data == "breaching" &&
      toset(flatten([for q in aws_cloudwatch_metric_alarm.watch[0].metric_query : [for m in q.metric : m.dimensions.Resource]])) ==
      toset(["runner-keeper-desk:watch"]) &&
      one([for q in aws_cloudwatch_metric_alarm.watch[0].metric_query : q.expression if q.id == "good"]) == "rounds - bad" &&
    aws_lambda_function_event_invoke_config.watch[0].qualifier == "watch")
    error_message = "The alarm on the watch counts the good rounds of the watch alone, and no figure is a breach."
  }
  assert {
    condition     = alltrue([for a in aws_cloudwatch_metric_alarm.keeper : a.treat_missing_data == "notBreaching" && length(a.alarm_actions) == 1])
    error_message = "The other alarms ring on a figure, and reach somebody."
  }

  # Each role's rights, whole: what is not here is refused.
  assert {
    condition = { for s in jsondecode(aws_iam_role_policy.keeper.policy).Statement : s.Sid => [s.Effect, flatten([s.Action]), s.Resource] } == {
      OwnTable = ["Allow", ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem", "dynamodb:Scan"],
      "arn:aws:dynamodb:us-east-2:111122223333:table/runner-keeper"]
      AskForARegistration = ["Allow", ["lambda:InvokeFunction"], "arn:aws:lambda:us-west-1:111122223333:function:runner-keeper-desk"]
    }
    error_message = "The program has its table and the desk: no secret, no key, no other table, and not the watch."
  }
  assert {
    condition = { for s in jsondecode(aws_iam_role_policy.start.policy).Statement : s.Sid => [s.Effect, flatten([s.Action]), s.Resource] } == {
      SignIn = ["Allow", ["ecr:GetAuthorizationToken"], "*"]
      Pull = ["Allow", ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"],
      "arn:aws:ecr:us-east-2:111122223333:repository/runner-keeper"]
      RecordKey = ["Allow", ["ssm:GetParameters"], "arn:aws:ssm:us-east-2:111122223333:parameter/runner-keeper/record-key"]
      OwnLog    = ["Allow", ["logs:CreateLogStream", "logs:PutLogEvents"], "arn:aws:logs:us-west-1:111122223333:log-group:/runner-keeper/keeper:log-stream:*"]
    }
    error_message = "ECS's start has the image, the record's key and the log."
  }
  assert {
    condition = { for s in jsondecode(aws_iam_role_policy.desk.policy).Statement : s.Sid => [s.Effect, flatten([s.Action]), s.Resource] } == {
      OwnLog                = ["Allow", ["logs:CreateLogStream", "logs:PutLogEvents"], "arn:aws:logs:us-west-1:111122223333:log-group:/aws/lambda/runner-keeper-desk:log-stream:*"]
      RunnersApp            = ["Allow", ["secretsmanager:GetSecretValue"], "arn:aws:secretsmanager:us-west-1:111122223333:secret:example"]
      ReadTheTablesOpenPart = ["Allow", ["dynamodb:GetItem", "dynamodb:Scan"], "arn:aws:dynamodb:us-east-2:111122223333:table/runner-keeper"]
      ItsFigures            = ["Allow", ["cloudwatch:PutMetricData"], "*"]
    }
    error_message = "The desk has the App, the table's open part, its figures and its log: it writes no item and reads no key."
  }
  assert {
    condition = one([for s in jsondecode(aws_iam_role_policy.desk.policy).Statement : s.Condition if s.Sid == "ReadTheTablesOpenPart"]) == {
      "ForAllValues:StringEquals" = { "dynamodb:Attributes" = ["job", "epoch", "beat", "at", "state", "plain"] }
      Null                        = { "dynamodb:Attributes" = "false" }
      StringEqualsIfExists        = { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" }
    }
    error_message = "A read by the desk names its attributes, and what is sealed is not among them."
  }
  assert {
    condition = (aws_ecs_task_definition.keeper[0].task_role_arn == aws_iam_role.keeper.arn &&
      aws_ecs_task_definition.keeper[0].execution_role_arn == aws_iam_role.start.arn &&
    !strcontains(jsonencode(jsondecode(aws_ecs_task_definition.keeper[0].container_definitions)[0].environment), "RECORD_KEY"))
    error_message = "The program runs with its own role, and the key comes from where it rests."
  }
  assert {
    condition = alltrue([for role in [aws_iam_role.keeper, aws_iam_role.start] :
    jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "111122223333"])
    error_message = "ECS takes the roles for this account alone."
  }
}

run "an_image_by_tag_is_refused" {
  command = plan
  variables {
    keeper = {
      image = "latest", runner_version = "2.999.0", machines = ["example-machine"], ask = ["example-ask"], end = ["example-end"]
    }
  }
  expect_failures = [aws_ecs_task_definition.keeper]
}

run "a_keeper_without_a_machine_is_refused" {
  command = plan
  variables {
    keeper = {
      image    = "sha256:0000000000000000000000000000000000000000000000000000000000000000", runner_version = "2.999.0"
      machines = [], ask = ["example-ask"], end = ["example-end"]
    }
  }
  expect_failures = [aws_ecs_task_definition.keeper]
}
