# The keepers of dolphin-labs' virtual runners (dolphin-labs#14605): two small copies of one program that take jobs from GitHub,
# write each down, hand it to a machine and renew it. Either may end at any moment; the other goes on from the table. What the
# program does is in dolphin-labs, dolphin-ci/runner/README.md. The choices here, and the cost, are in runner-keeper.tf.
#
# Two regions: the keepers and their table are beside the runners in Ohio (aws.home); the runners App's secret, the desk that uses it,
# the logs and the alarms are in us-west-1, as the launcher's are (the default provider).

terraform {
  required_providers {
    aws = {
      source                = "hashicorp/aws"
      configuration_aliases = [aws.home]
    }
    random = {
      source = "hashicorp/random"
    }
  }
}

variable "enabled" {
  description = "Two keepers run, the watch runs and the alarms exist. Off: what costs nothing stays"
  type        = bool
}

variable "keeper" {
  description = "What the keepers are started with; read only when enabled"
  type = object({
    image          = string       # sha256:..., in this module's repository
    runner_version = string       # of GitHub's runner in the VMs' image
    machines       = list(string) # the ids of the machines that take jobs
    ask            = list(string) # the command that reaches a machine's supervisor; {id} is the machine's
    end            = list(string) # the command that ends a machine and leaves with 0 once its cloud has confirmed it
  })
}

variable "account_id" { type = string }
variable "vpc_id" { type = string }
variable "subnet_ids" { type = list(string) }
variable "alarm_actions" { type = list(string) }

variable "app_secret" {
  description = "The runners App's secret"
  type        = object({ name = string, arn = string })
}

variable "desk_env" {
  description = "What app_runner.py needs to ask for a registration in the Dolphin group"
  type        = map(string)
}

variable "desk_zip" {
  type = object({ path = string, hash = string })
}

variable "image_writer" {
  description = "The GitHub identity that may push an image: one workflow file on dolphin-labs' main"
  type        = object({ provider_arn = string, sub = string, workflow = string })
}

data "aws_region" "home" {
  provider = aws.home
}

data "aws_region" "desk" {}

locals {
  name   = "runner-keeper"
  copies = 2
  on     = var.enabled ? 1 : 0
  home   = data.aws_region.home.region
  desk   = data.aws_region.desk.region

  # CONFIG of keeper.cjs, "serve". The registration is asked of the desk by the program in the image.
  config = {
    table    = aws_dynamodb_table.record.name
    region   = local.home
    jit      = ["node", "register.cjs", local.desk, aws_lambda_function.desk.function_name, "{name}"]
    version  = var.keeper.runner_version
    arch     = "ARM64"
    machines = var.keeper.machines
    ask      = var.keeper.ask
    end      = var.keeper.end
  }

  # The config on descriptor 3 and the record's key as the only line of the input, so that no file holds either and no program that
  # the keeper starts inherits the key.
  start = <<-EOT
    key=$RECORD_KEY config=$KEEPER_CONFIG
    unset RECORD_KEY KEEPER_CONFIG
    exec node keeper.cjs serve /dev/fd/3 3<<CONFIG <<KEY
    $config
    CONFIG
    $key
    KEY
  EOT
}

# ============================================ the record
# One item a job and one for whose turn it is (record.cjs). A job's message and its runner's key are sealed in it with the key below
# before they leave a keeper, and the write that ends the job drops them.
resource "aws_dynamodb_table" "record" {
  provider     = aws.home
  name         = local.name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "job"

  attribute {
    name = "job"
    type = "S"
  }

  # An ended job goes a day after its end; one whose message has died, with the message's token. DynamoDB may take two days more.
  ttl {
    attribute_name = "expires"
    enabled        = true
  }

  # No backups, and none to be added (the design's rule 9, dolphin-labs#14605): a table put back would bring ended jobs back as open
  # ones, with their sealed messages. When the table is lost, the jobs it held end at GitHub 10 minutes after their last renewal.
  point_in_time_recovery {
    enabled = false
  }

  tags = { Name = local.name, Project = "dolphin-labs" }
}

# In Terraform's state too, which only administration reads. Another one: apply with -replace, when no job is open.
resource "random_bytes" "record_key" {
  length = 32
}

resource "aws_ssm_parameter" "record_key" {
  provider    = aws.home
  name        = "/${local.name}/record-key"
  description = "Seals what is secret in the table ${local.name}. Read by the keepers' start alone"
  type        = "SecureString"
  value       = random_bytes.record_key.base64
  tags        = { Name = "${local.name}-record-key", Project = "dolphin-labs" }
}

# ============================================ the image
resource "aws_ecr_repository" "keeper" {
  provider             = aws.home
  name                 = local.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration {
    scan_on_push = true
  }
  tags = { Name = local.name, Project = "dolphin-labs" }
}

resource "aws_ecr_lifecycle_policy" "keeper" {
  provider   = aws.home
  repository = aws_ecr_repository.keeper.name
  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Expire untagged images after 7 days"
        selection    = { tagStatus = "untagged", countType = "sinceImagePushed", countUnit = "days", countNumber = 7 }
        action       = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Keep the last 50 images so a pinned digest is not expired during bursts"
        selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 50 }
        action       = { type = "expire" }
      },
    ]
  })
}

resource "aws_iam_role" "image_writer" {
  name                 = "${local.name}-image-writer"
  description          = "Assumed by ${var.image_writer.workflow} via GitHub OIDC: push an image of the keeper"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = var.image_writer.provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = var.image_writer.sub
          "token.actions.githubusercontent.com:job_workflow_ref" = var.image_writer.workflow
        }
      }
    }]
  })
  tags = { Name = "${local.name}-image-writer", Project = "dolphin-labs" }
}

resource "aws_iam_role_policy" "image_writer" {
  name = "push"
  role = aws_iam_role.image_writer.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "SignIn", Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Sid    = "Push"
        Effect = "Allow"
        Action = ["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload",
        "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
        Resource = aws_ecr_repository.keeper.arn
      },
    ]
  })
}

# ============================================ the keepers' two roles
locals {
  # Only ECS acting for this account, as for every task here.
  task_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:aws:ecs:${local.home}:${var.account_id}:*" }
      }
    }]
  })
}

# What the program itself may do: its table, and one registration at a time. Not the App's key, and no machine yet: the right to end one
# comes with the first machine, for that machine's tag alone.
resource "aws_iam_role" "keeper" {
  name               = local.name
  description        = "The keeper of dolphin-labs' virtual runners: its table, and asking the desk for a registration"
  assume_role_policy = local.task_trust
  tags               = { Name = local.name, Project = "dolphin-labs" }
}

resource "aws_iam_role_policy" "keeper" {
  name = "own-table-and-registrations"
  role = aws_iam_role.keeper.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OwnTable"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem", "dynamodb:Scan"]
        Resource = aws_dynamodb_table.record.arn
      },
      {
        Sid      = "AskForARegistration"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.desk.arn
      },
    ]
  })
}

# What ECS does before the program runs. The program cannot take this role.
resource "aws_iam_role" "start" {
  name               = "${local.name}-start"
  description        = "ECS starting a keeper: its image, the record's key, its log"
  assume_role_policy = local.task_trust
  tags               = { Name = "${local.name}-start", Project = "dolphin-labs" }
}

resource "aws_iam_role_policy" "start" {
  name = "image-key-and-log"
  role = aws_iam_role.start.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "SignIn", Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Sid      = "Pull"
        Effect   = "Allow"
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"]
        Resource = aws_ecr_repository.keeper.arn
      },
      { Sid = "RecordKey", Effect = "Allow", Action = "ssm:GetParameters", Resource = aws_ssm_parameter.record_key.arn },
      {
        Sid      = "OwnLog"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.keeper.arn}:log-stream:*"
      },
    ]
  })
}

# ============================================ the keepers
resource "aws_cloudwatch_log_group" "keeper" {
  name              = "/${local.name}/keeper"
  retention_in_days = 30
}

resource "aws_ecs_cluster" "keeper" {
  provider = aws.home
  name     = local.name
  # Its metrics are paid for, and the watch says more.
  setting {
    name  = "containerInsights"
    value = "disabled"
  }
  tags = { Name = local.name, Project = "dolphin-labs" }
}

resource "aws_ecs_cluster_capacity_providers" "keeper" {
  provider           = aws.home
  cluster_name       = aws_ecs_cluster.keeper.name
  capacity_providers = ["FARGATE_SPOT"]
}

# Nothing comes in. Out: GitHub and AWS. The way to a machine is opened with the first machine.
resource "aws_security_group" "keeper" {
  provider    = aws.home
  name        = local.name
  description = "Keepers of dolphin-labs virtual runners: no inbound, outbound HTTPS"
  vpc_id      = var.vpc_id
  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "GitHub and AWS"
  }
  tags = { Name = local.name, Project = "dolphin-labs" }
}

resource "aws_ecs_task_definition" "keeper" {
  provider                 = aws.home
  count                    = local.on
  family                   = local.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = "256"
  memory                   = "512"
  execution_role_arn       = aws_iam_role.start.arn
  task_role_arn            = aws_iam_role.keeper.arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name                   = "keeper"
    image                  = "${aws_ecr_repository.keeper.repository_url}@${var.keeper.image}"
    essential              = true
    readonlyRootFilesystem = true
    command                = ["sh", "-c", local.start]
    linuxParameters        = { initProcessEnabled = true }
    environment            = [{ name = "KEEPER_CONFIG", value = jsonencode(local.config) }]
    secrets                = [{ name = "RECORD_KEY", valueFrom = aws_ssm_parameter.record_key.arn }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.keeper.name
        "awslogs-region"        = local.desk
        "awslogs-stream-prefix" = "keeper"
      }
    }
  }])

  lifecycle {
    precondition {
      condition     = can(regex("^sha256:[0-9a-f]{64}$", var.keeper.image))
      error_message = "The keeper's image is named by its digest, sha256:...: push one first (runner-keeper.tf)."
    }
    precondition {
      condition     = length(var.keeper.machines) > 0 && length(var.keeper.ask) > 0 && length(var.keeper.end) > 0 && var.keeper.runner_version != ""
      error_message = "A keeper without a machine takes jobs that nothing runs: name a machine, the commands that reach and end it, and the runner's version."
    }
  }

  tags = { Name = local.name, Project = "dolphin-labs" }
}

# Spot: a keeper may be taken away at any moment, and the other goes on. When Spot has no room for either, the alarm on the turn
# says so after five minutes, and a job is lost after ten.
resource "aws_ecs_service" "keeper" {
  provider                           = aws.home
  count                              = local.on
  name                               = local.name
  cluster                            = aws_ecs_cluster.keeper.id
  task_definition                    = aws_ecs_task_definition.keeper[0].arn
  desired_count                      = local.copies
  deployment_minimum_healthy_percent = 50
  deployment_maximum_percent         = 200

  capacity_provider_strategy {
    capacity_provider = "FARGATE_SPOT"
    weight            = 1
  }

  # A public address, since GitHub's broker has no IPv6 and this network no NAT.
  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = [aws_security_group.keeper.id]
    assign_public_ip = true
  }

  tags       = { Name = local.name, Project = "dolphin-labs" }
  depends_on = [aws_ecs_cluster_capacity_providers.keeper, aws_iam_role_policy.keeper, aws_iam_role_policy.start]
}
