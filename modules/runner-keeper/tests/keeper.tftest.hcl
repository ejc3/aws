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
mock_provider "tls" {}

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
  target = aws_ssm_parameter.machine_key
  values = { arn = "arn:aws:ssm:us-east-2:111122223333:parameter/runner-keeper/machine-key" }
}
override_resource {
  target = aws_security_group.keeper
  values = { id = "sg-example-keeper" }
}
override_resource {
  target = aws_security_group.machine
  values = { id = "sg-example-machine" }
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
    machines       = [{ id = "example-machine", address = "192.0.2.1", host_key = "ssh-ed25519 AAAA" }]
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
    keeper  = { image = "", runner_version = "", machines = [] }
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
    condition = { for s in jsondecode(aws_iam_role_policy.keeper.policy).Statement : s.Sid => [s.Effect, flatten([s.Action]), s.Resource, try(s.Condition, null)] } == {
      OwnTable = ["Allow", ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem", "dynamodb:Scan"],
      "arn:aws:dynamodb:us-east-2:111122223333:table/runner-keeper", null]
      AskForARegistration = ["Allow", ["lambda:InvokeFunction"], "arn:aws:lambda:us-west-1:111122223333:function:runner-keeper-desk", null]
      LookAtMachines = ["Allow", ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus"], "*",
      { StringEquals = { "aws:RequestedRegion" = "us-east-2" } }]
      EndAMachine = ["Allow", ["ec2:TerminateInstances"], "arn:aws:ec2:us-east-2:111122223333:instance/*",
      { StringEquals = { "aws:ResourceTag/runner-keeper-machine" = "true" } }]
    }
    error_message = "The program has its table, the desk, and the end of a machine with the tag: no secret, no key, no other table, and not the watch."
  }
  # The way to a machine: from the keepers' group to the machines', one port, and nothing else comes in to either.
  assert {
    condition = (aws_vpc_security_group_ingress_rule.machine.security_group_id == "sg-example-machine" &&
      aws_vpc_security_group_ingress_rule.machine.referenced_security_group_id == "sg-example-keeper" &&
      aws_vpc_security_group_ingress_rule.machine.from_port == 22 && aws_vpc_security_group_ingress_rule.machine.to_port == 22 &&
      toset([for rule in aws_security_group.keeper.egress : join(" ", concat([tostring(rule.from_port), tostring(rule.to_port)],
      tolist(coalesce(rule.cidr_blocks, [])), tolist(coalesce(rule.security_groups, []))))]) ==
    toset(["443 443 0.0.0.0/0", "22 22 sg-example-machine"]))
    error_message = "ssh goes from the keepers to the machines' group, and nowhere else."
  }
  assert {
    condition = (jsondecode(jsondecode(aws_ecs_task_definition.keeper[0].container_definitions)[0].environment[0].value).end ==
      ["node", "end.cjs", "us-east-2", "sg-example-machine", "{id}", "{silence}"] &&
      jsondecode(jsondecode(aws_ecs_task_definition.keeper[0].container_definitions)[0].environment[0].value).ssh.dir ==
    jsondecode(aws_ecs_task_definition.keeper[0].container_definitions)[0].mountPoints[0].containerPath)
    error_message = "A machine is ended by the program that looks at it first, and the key's folder is the volume."
  }
  assert {
    condition = { for s in jsondecode(aws_iam_role_policy.start.policy).Statement : s.Sid => [s.Effect, flatten([s.Action]), s.Resource] } == {
      SignIn = ["Allow", ["ecr:GetAuthorizationToken"], "*"]
      Pull = ["Allow", ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"],
      "arn:aws:ecr:us-east-2:111122223333:repository/runner-keeper"]
      Keys = ["Allow", ["ssm:GetParameters"], ["arn:aws:ssm:us-east-2:111122223333:parameter/runner-keeper/record-key",
      "arn:aws:ssm:us-east-2:111122223333:parameter/runner-keeper/machine-key"]]
      OwnLog = ["Allow", ["logs:CreateLogStream", "logs:PutLogEvents"], "arn:aws:logs:us-west-1:111122223333:log-group:/runner-keeper/keeper:log-stream:*"]
    }
    error_message = "ECS's start has the image, the two keys and the log."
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
    !strcontains(jsonencode(jsondecode(aws_ecs_task_definition.keeper[0].container_definitions)[0].environment), "_KEY"))
    error_message = "The program runs with its own role, and the keys come from where they rest."
  }
  assert {
    condition = alltrue([for role in [aws_iam_role.keeper, aws_iam_role.start] :
    jsondecode(role.assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "111122223333"])
    error_message = "ECS takes the roles for this account alone."
  }
}

# A move: each machine's own key opens one command on a neighbour of its kind, and nothing anywhere else.
run "a_key_opens_one_command_on_its_neighbours" {
  command = apply
  variables {
    keeper = {
      image = "sha256:0000000000000000000000000000000000000000000000000000000000000000", runner_version = "2.999.0"
      machines = [
        { id = "one", address = "192.0.2.1", cpu = "a", on_demand = true, host_key = "ssh-ed25519 ${join("", [for i in range(68) : "A"])}", move_key = "ssh-ed25519 ${join("", [for i in range(68) : "B"])}" },
        { id = "two", address = "192.0.2.2", cpu = "a", host_key = "ssh-ed25519 ${join("", [for i in range(68) : "C"])}", move_key = "ssh-ed25519 ${join("", [for i in range(68) : "D"])}" },
        { id = "other-kind", address = "192.0.2.3", cpu = "b", host_key = "ssh-ed25519 ${join("", [for i in range(68) : "E"])}", move_key = "ssh-ed25519 ${join("", [for i in range(68) : "F"])}" },
        { id = "no-key", address = "192.0.2.4", cpu = "a", host_key = "ssh-ed25519 ${join("", [for i in range(68) : "G"])}" },
      ]
    }
  }
  assert {
    condition = { for id, one in output.moves : id => [one.user, one.authorized_keys, one.known_hosts, keys(one.neighbours)] } == {
      one = ["mover", ["restrict,command=\"/opt/node/bin/node /opt/runner/move.cjs receive /mnt/fcvm-btrfs/move-in\" ssh-ed25519 ${join("", [for i in range(68) : "D"])}"],
      ["two ssh-ed25519 ${join("", [for i in range(68) : "C"])}"], ["two"]]
      two = ["mover", ["restrict,command=\"/opt/node/bin/node /opt/runner/move.cjs receive /mnt/fcvm-btrfs/move-in\" ssh-ed25519 ${join("", [for i in range(68) : "B"])}"],
      ["one ssh-ed25519 ${join("", [for i in range(68) : "A"])}"], ["one"]]
      other-kind = ["mover", [], [], []]
    }
    error_message = "A machine lets in the keys of its neighbours of the same kind, for one command, and knows their host keys: not its own, not another kind's."
  }
  assert {
    condition = alltrue([for rule in [aws_vpc_security_group_ingress_rule.move, aws_vpc_security_group_egress_rule.move] :
      rule.security_group_id == "sg-example-machine" && rule.referenced_security_group_id == "sg-example-machine" &&
    rule.from_port == 22 && rule.to_port == 22 && rule.ip_protocol == "tcp"])
    error_message = "Between machines there is ssh and nothing else."
  }
  assert {
    condition     = !strcontains(aws_ecs_task_definition.keeper[0].container_definitions, "move_key")
    error_message = "A keeper has no use for the machines' keys to each other."
  }
}

run "a_move_key_with_a_second_line_is_refused" {
  command = plan
  variables {
    keeper = {
      image    = "sha256:0000000000000000000000000000000000000000000000000000000000000000", runner_version = "2.999.0"
      machines = [{ id = "one", address = "192.0.2.1", cpu = "a", host_key = "ssh-ed25519 ${join("", [for i in range(68) : "A"])}", move_key = "ssh-ed25519 ${join("", [for i in range(68) : "B"])}\nssh-ed25519 AAAA" }]
    }
  }
  expect_failures = [var.keeper]
}

run "one_key_for_two_machines_is_refused" {
  command = plan
  variables {
    keeper = {
      image = "sha256:0000000000000000000000000000000000000000000000000000000000000000", runner_version = "2.999.0"
      machines = [
        { id = "one", address = "192.0.2.1", cpu = "a", host_key = "ssh-ed25519 ${join("", [for i in range(68) : "A"])}", move_key = "ssh-ed25519 ${join("", [for i in range(68) : "B"])}" },
        { id = "two", address = "192.0.2.2", cpu = "a", host_key = "ssh-ed25519 ${join("", [for i in range(68) : "C"])}", move_key = "ssh-ed25519 ${join("", [for i in range(68) : "B"])}" },
      ]
    }
  }
  expect_failures = [var.keeper]
}

run "an_image_by_tag_is_refused" {
  command = plan
  variables {
    keeper = {
      image    = "latest", runner_version = "2.999.0"
      machines = [{ id = "example-machine", address = "192.0.2.1", host_key = "ssh-ed25519 AAAA" }]
    }
  }
  expect_failures = [aws_ecs_task_definition.keeper]
}

run "a_keeper_without_a_machine_is_refused" {
  command = plan
  variables {
    keeper = {
      image    = "sha256:0000000000000000000000000000000000000000000000000000000000000000", runner_version = "2.999.0"
      machines = [{ id = "example-machine", address = "192.0.2.1", host_key = "ssh-ed25519 AAAA", leaving = true }]
    }
  }
  expect_failures = [aws_ecs_task_definition.keeper]
}
