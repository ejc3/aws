# Two trials of how AWS behaves, for the tasks that restore a Family environment (modules/family-restore-tasks; README.md, "Family's practice
# trial"): is a task's session named after the task, and can a terminal be opened into a container without a shell? In Family's staging account, in a
# cluster of its own, with nothing of Family's in it: no data, no secret, no key, and no right to any. The coordinator of Family's work agreed on 2026-12-24. It is over, and all of it gone, as soon as the file family-practice-trial.over is here: the pull request that adds that one file
# can be merged whatever else has changed.
locals {
  family_practice_trial_enabled = !fileexists("${path.root}/family-practice-trial.over")

  family_practice_trial         = "family-practice-trial"
  family_practice_trial_account = module.family_account.account_id
  # Node and nothing else, not even a shell: Google's distroless image, by its digest.
  family_practice_trial_image = "gcr.io/distroless/nodejs24-debian13@sha256:51e7a46572a894c9c7be64145d557fc3f9ae167d52b86aa9dcf8daea99d06e55"
  family_practice_trial_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = local.family_practice_trial_account } }
    }]
  })
}

data "aws_vpc" "family_practice_trial" {
  count    = local.family_practice_trial_enabled ? 1 : 0
  provider = aws.family
  default  = true
}

data "aws_subnets" "family_practice_trial" {
  count    = local.family_practice_trial_enabled ? 1 : 0
  provider = aws.family
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.family_practice_trial[0].id]
  }
}

resource "aws_security_group" "family_practice_trial" {
  count       = local.family_practice_trial_enabled ? 1 : 0
  provider    = aws.family
  name        = local.family_practice_trial
  description = "The practice trial: https out, nothing in"
  vpc_id      = data.aws_vpc.family_practice_trial[0].id
}

resource "aws_vpc_security_group_egress_rule" "family_practice_trial" {
  count             = local.family_practice_trial_enabled ? 1 : 0
  provider          = aws.family
  security_group_id = aws_security_group.family_practice_trial[0].id
  description       = "The image, the log, the terminal and the one question to AWS"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_cloudwatch_log_group" "family_practice_trial" {
  count             = local.family_practice_trial_enabled ? 1 : 0
  provider          = aws.family
  name              = "/ecs/${local.family_practice_trial}"
  retention_in_days = 7
}

resource "aws_ecs_cluster" "family_practice_trial" {
  count    = local.family_practice_trial_enabled ? 1 : 0
  provider = aws.family
  name     = local.family_practice_trial
  configuration {
    execute_command_configuration {
      logging = "NONE" # as the restores' own cluster has it
    }
  }
}

resource "aws_iam_role" "family_practice_trial" {
  for_each           = toset(local.family_practice_trial_enabled ? ["task", "execution"] : [])
  provider           = aws.family
  name               = "${local.family_practice_trial}-${each.key}"
  assume_role_policy = local.family_practice_trial_trust
}

resource "aws_iam_role_policy" "family_practice_trial" {
  for_each = local.family_practice_trial_enabled ? {
    # A terminal, and nothing else. To ask AWS who one is needs no right.
    task      = { actions = ["ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"], resource = "*" }
    execution = { actions = ["logs:CreateLogStream", "logs:PutLogEvents"], resource = "${aws_cloudwatch_log_group.family_practice_trial[0].arn}:*" }
  } : {}
  provider = aws.family
  name     = "all-it-may"
  role     = aws_iam_role.family_practice_trial[each.key].id
  policy   = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = each.value.actions, Resource = each.value.resource }] })
}

resource "aws_ecs_task_definition" "family_practice_trial" {
  count                    = local.family_practice_trial_enabled ? 1 : 0
  provider                 = aws.family
  family                   = local.family_practice_trial
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  task_role_arn            = aws_iam_role.family_practice_trial["task"].arn
  execution_role_arn       = aws_iam_role.family_practice_trial["execution"].arn
  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }
  container_definitions = jsonencode([{
    name        = "trial"
    image       = local.family_practice_trial_image
    essential   = true
    command     = ["--input-type=module", "-e", file("${path.root}/scripts/family-practice-trial.mjs")]
    environment = [{ name = "TRIAL_ROLE", value = aws_iam_role.family_practice_trial["task"].name }]
    logConfiguration = {
      logDriver = "awslogs"
      options   = { awslogs-group = aws_cloudwatch_log_group.family_practice_trial[0].name, awslogs-region = var.aws_region, awslogs-stream-prefix = "trial" }
    }
  }])
}

# What scripts/family-practice-trial.sh starts the task with.
output "family_practice_trial" {
  value = local.family_practice_trial_enabled ? {
    account         = local.family_practice_trial_account
    task_definition = aws_ecs_task_definition.family_practice_trial[0].arn
    subnets         = data.aws_subnets.family_practice_trial[0].ids
    security_group  = aws_security_group.family_practice_trial[0].id
  } : null
}
