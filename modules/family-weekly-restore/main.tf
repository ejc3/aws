# Once a week, in the backup account, the newest nightly copy is restored into a database that lives and dies with the task: README.md, "Family
# production's weekly test restore". The program is dolphin-labs' (apps/family/server/src/weekly.ts), in the nightly copy's own image.

locals {
  name       = "family-weekly-restore"
  repository = "dolphin-labs"
  oidc       = "token.actions.githubusercontent.com"
  bucket_arn = "arn:aws:s3:::${var.copies.primary_bucket}"
  copies     = "${local.bucket_arn}/dumps/*"
  arn        = "${var.region}:${var.account_id}"
  # The AWS CLI from Amazon's own public registry: 2.32.20, both platforms.
  fetch_image = "public.ecr.aws/aws-cli/aws-cli@sha256:7ff875b29d357ea1bb1a8e21fab6ab5cecaa9bf55029da1a7db029bfb4d960ab"
  by_workflow = var.program == null
  # Whichever way it comes, it is what the task's image and the right to pull it are made from.
  program = local.by_workflow ? {
    arn   = one(aws_ecr_repository.program[*].arn)
    image = "${one(aws_ecr_repository.program[*].repository_url)}:current"
    } : {
    arn   = var.program.repository_arn
    image = "${var.program.repository_url}@${var.program.digest}"
  }
  work  = "/work"
  owner = "999:999" # postgres in the program's image
  logs = {
    logDriver = "awslogs"
    options   = { awslogs-group = aws_cloudwatch_log_group.this.name, awslogs-region = var.region }
  }
  ecs_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:aws:ecs:${local.arn}:*" }
      }
    }]
  })
}

# ------------------------------------------------------------ the program: production's nightly copy's, brought by the same workflow (or `program`)
resource "aws_ecr_repository" "program" {
  count                = local.by_workflow ? 1 : 0
  name                 = "family-backup/dump"
  image_tag_mutability = "MUTABLE" # `current` moves with each image that production's schedule was given
  force_delete         = true      # only copies of images: with the switch off, everything here goes
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecr_lifecycle_policy" "program" {
  count      = local.by_workflow ? 1 : 0
  repository = aws_ecr_repository.program[0].name
  policy = jsonencode({ rules = [{
    rulePriority = 1
    description  = "Images that `current` has left"
    selection    = { tagStatus = "untagged", countType = "sinceImagePushed", countUnit = "days", countNumber = 30 }
    action       = { type = "expire" }
  }] })
}

resource "aws_iam_openid_connect_provider" "github" {
  count          = local.by_workflow ? 1 : 0
  url            = "https://${local.oidc}"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "push" {
  count = local.by_workflow ? 1 : 0
  name  = "family-backup-dump-ci"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github[0].arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = {
        "${local.oidc}:aud"              = "sts.amazonaws.com"
        "${local.oidc}:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:${var.release_environment}"
        "${local.oidc}:ref"              = "refs/heads/main"
        "${local.oidc}:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-dump-release.yml@refs/heads/main"
      } }
    }]
  })
}

resource "aws_iam_role_policy" "push" {
  count = local.by_workflow ? 1 : 0
  name  = "publish-the-weekly-program-only"
  role  = aws_iam_role.push[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
          "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage",
        ]
        Resource = aws_ecr_repository.program[0].arn
      },
    ]
  })
}

resource "github_actions_environment_variable" "release" {
  for_each = local.by_workflow ? {
    FAMILY_BACKUP_DUMP_PUSH_ROLE_ARN = aws_iam_role.push[0].arn
    FAMILY_BACKUP_DUMP_REPOSITORY    = aws_ecr_repository.program[0].repository_url
  } : {}
  repository    = local.repository
  environment   = var.release_environment
  variable_name = each.key
  value         = each.value
}

# ------------------------------------------------------------ a network of its own: out by https, nothing in
data "aws_availability_zones" "here" {
  state = "available"
}

# Its default group is emptied in default-security-groups.tf, as every network's is.
resource "aws_vpc" "this" {
  cidr_block           = "10.79.0.0/24"
  enable_dns_hostnames = true
  tags                 = { Name = local.name }
}

resource "aws_internet_gateway" "this" {
  vpc_id = aws_vpc.this.id
}

resource "aws_subnet" "this" {
  count             = 2
  vpc_id            = aws_vpc.this.id
  cidr_block        = cidrsubnet(aws_vpc.this.cidr_block, 2, count.index)
  availability_zone = data.aws_availability_zones.here.names[count.index]
  tags              = { Name = local.name }
}

resource "aws_route_table" "this" {
  vpc_id = aws_vpc.this.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.this.id
  }
}

resource "aws_route_table_association" "this" {
  count          = 2
  subnet_id      = aws_subnet.this[count.index].id
  route_table_id = aws_route_table.this.id
}

resource "aws_security_group" "task" {
  name        = local.name
  description = "The weekly test restore: https out, nothing in"
  vpc_id      = aws_vpc.this.id
}

resource "aws_vpc_security_group_egress_rule" "https" {
  security_group_id = aws_security_group.task.id
  description       = "The copy, the images and the log"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.this.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.this.id]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Principal = "*", Action = "s3:ListBucket", Resource = local.bucket_arn },
      { Effect = "Allow", Principal = "*", Action = "s3:GetObject", Resource = local.copies },
      # where ECR keeps the layers of the program's image in this Region
      { Effect = "Allow", Principal = "*", Action = "s3:GetObject", Resource = "arn:aws:s3:::prod-${var.region}-starport-layer-bucket/*" },
    ]
  })
}

# ------------------------------------------------------------ the task
resource "aws_cloudwatch_log_group" "this" {
  name              = "/ecs/${local.name}"
  retention_in_days = 90
}

resource "aws_iam_role" "execution" {
  name               = "${local.name}-execution"
  assume_role_policy = local.ecs_trust
}

resource "aws_iam_role_policy" "execution" {
  name = "start-the-weekly-task"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], Resource = local.program.arn },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.this.arn}:*" },
    ]
  })
}

# Both containers have it, as ECS gives a role to a task and not to a container. It reads the copies and can change nothing.
resource "aws_iam_role" "task" {
  name               = local.name
  assume_role_policy = local.ecs_trust
}

resource "aws_iam_role_policy" "task" {
  name = "read-the-copies-only"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "s3:ListBucket", Resource = local.bucket_arn, Condition = { StringEquals = { "s3:prefix" = "dumps/" } } },
      { Effect = "Allow", Action = "s3:GetObject", Resource = local.copies },
      {
        Effect = "Allow", Action = "kms:Decrypt", Resource = var.copies.primary_key_arn
        Condition = {
          StringEquals = { "kms:ViaService" = "s3.${var.region}.amazonaws.com" }
          StringLike   = { "kms:EncryptionContext:aws:s3:arn" = local.copies }
        }
      },
    ]
  })
}

resource "aws_ecs_cluster" "this" {
  name = local.name
}

resource "aws_ecs_task_definition" "this" {
  family                   = local.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 2048
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }
  ephemeral_storage {
    size_in_gib = var.disk_gib
  }
  volume {
    name = "work"
  }
  container_definitions = jsonencode([
    {
      name       = "fetch"
      image      = local.fetch_image
      essential  = false
      entryPoint = ["/bin/bash", "-c"]
      command    = [file("${path.module}/fetch.sh")]
      environment = [
        { name = "BUCKET", value = var.copies.primary_bucket },
        { name = "OWNER", value = local.owner },
        { name = "WORK", value = local.work },
      ]
      mountPoints      = [{ sourceVolume = "work", containerPath = local.work }]
      logConfiguration = merge(local.logs, { options = merge(local.logs.options, { awslogs-stream-prefix = "fetch" }) })
    },
    {
      name      = "restore"
      image     = local.program.image
      essential = true
      dependsOn = [{ containerName = "fetch", condition = "SUCCESS" }]
      # one copy lies there, and its name says when it was made
      command          = ["sh", "-c", "exec node apps/family/server/src/weekly.ts ${local.work}/copy/*.dump ${local.work}/db"]
      user             = local.owner
      mountPoints      = [{ sourceVolume = "work", containerPath = local.work }]
      logConfiguration = merge(local.logs, { options = merge(local.logs.options, { awslogs-stream-prefix = "restore" }) })
      stopTimeout      = 120
    },
  ])
}

# ------------------------------------------------------------ once a week
resource "aws_scheduler_schedule_group" "this" {
  name = local.name
}

resource "aws_iam_role" "schedule" {
  name = "${local.name}-schedule"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = var.account_id, "aws:SourceArn" = aws_scheduler_schedule_group.this.arn } }
    }]
  })
}

resource "aws_iam_role_policy" "schedule" {
  name = "start-the-weekly-task-only"
  role = aws_iam_role.schedule.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow", Action = "ecs:RunTask", Resource = "arn:aws:ecs:${local.arn}:task-definition/${local.name}:*"
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.this.arn } }
      },
      {
        Effect    = "Allow", Action = "iam:PassRole", Resource = aws_iam_role.execution.arn
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      {
        Effect    = "Allow", Action = "iam:PassRole", Resource = aws_iam_role.task.arn
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
    ]
  })
}

resource "aws_scheduler_schedule" "this" {
  name        = local.name
  group_name  = aws_scheduler_schedule_group.this.name
  description = "The weekly test restore of Family's newest nightly copy"
  # Three hours after the night's copy, and well before that is too old to pass (30 hours).
  schedule_expression          = "cron(30 6 ? * SUN *)"
  schedule_expression_timezone = "America/Los_Angeles"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = aws_ecs_cluster.this.arn
    role_arn = aws_iam_role.schedule.arn
    ecs_parameters {
      task_definition_arn = aws_ecs_task_definition.this.arn
      launch_type         = "FARGATE"
      task_count          = 1
      network_configuration {
        subnets          = aws_subnet.this[*].id
        security_groups  = [aws_security_group.task.id]
        assign_public_ip = true # the way out: nothing comes in
      }
    }
    retry_policy {
      maximum_event_age_in_seconds = 3600
      maximum_retry_attempts       = 5
    }
  }
  depends_on = [aws_iam_role_policy.schedule]
}

# ------------------------------------------------------------ has one passed lately?
resource "aws_cloudwatch_log_group" "watch" {
  name              = "/aws/lambda/${local.name}-watch"
  retention_in_days = 30
}

resource "aws_iam_role" "watch" {
  name = "${local.name}-watch"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "watch" {
  name = "say-when-the-last-one-passed"
  role = aws_iam_role.watch.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.watch.arn}:*" },
      { Effect = "Allow", Action = "cloudwatch:GetMetricStatistics", Resource = "*" }, # has no narrower form
      { Effect = "Allow", Action = "logs:FilterLogEvents", Resource = [aws_cloudwatch_log_group.this.arn, "${aws_cloudwatch_log_group.this.arn}:*"] },
    ]
  })
}

data "archive_file" "watch" {
  type        = "zip"
  output_path = "${path.root}/.terraform/${local.name}-watch.zip"
  source {
    filename = "watch.py"
    content  = file("${path.module}/watch.py")
  }
}

resource "aws_lambda_function" "watch" {
  function_name    = "${local.name}-watch"
  role             = aws_iam_role.watch.arn
  runtime          = "python3.13"
  handler          = "watch.handler"
  architectures    = ["arm64"]
  filename         = data.archive_file.watch.output_path
  source_code_hash = data.archive_file.watch.output_base64sha256
  timeout          = 30
  environment {
    variables = { TASK = local.name, TASK_DEFINITION = aws_ecs_task_definition.this.arn, LOG_GROUP = aws_cloudwatch_log_group.this.name }
  }
  depends_on = [aws_iam_role_policy.watch, aws_cloudwatch_log_group.watch]
}

locals {
  watch_rules = {
    ended = { pattern = jsonencode({
      source        = ["aws.ecs"]
      "detail-type" = ["ECS Task State Change"]
      detail        = { clusterArn = [aws_ecs_cluster.this.arn], lastStatus = ["STOPPED"] }
    }), schedule = null }
    look = { pattern = null, schedule = "rate(6 hours)" }
  }
}

resource "aws_cloudwatch_event_rule" "watch" {
  for_each            = local.watch_rules
  name                = "${local.name}-${each.key}"
  event_pattern       = each.value.pattern
  schedule_expression = each.value.schedule
}

resource "aws_cloudwatch_event_target" "watch" {
  for_each = local.watch_rules
  rule     = aws_cloudwatch_event_rule.watch[each.key].name
  arn      = aws_lambda_function.watch.arn
}

resource "aws_lambda_permission" "watch" {
  for_each      = local.watch_rules
  statement_id  = "AllowRule-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.watch.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.watch[each.key].arn
}

resource "aws_cloudwatch_metric_alarm" "overdue" {
  alarm_name          = "family-backup-weekly-restore-overdue"
  alarm_description   = "No nightly copy of Family's database has passed its weekly test restore for 8 days, or nothing says so. It also fires when it is first switched on, until the first pass."
  namespace           = "Family/Backup"
  metric_name         = "HoursSinceWeeklyRestore"
  dimensions          = { Task = local.name }
  statistic           = "Maximum"
  period              = 43200
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 192
  treat_missing_data  = "breaching"
  alarm_actions       = [var.alarm_topic_arn]
}

resource "aws_cloudwatch_metric_alarm" "differ" {
  alarm_name          = "family-backup-weekly-restore-programs"
  alarm_description   = "Two weekly test restores running, the nightly copy was made by another release's program than the one that tested it. One of them has stopped following the releases: README.md, \"Family production's nightly copy: its image\"."
  namespace           = "Family/Backup"
  metric_name         = "WeeklyProgramsDiffer"
  dimensions          = { Task = local.name }
  statistic           = "Maximum"
  period              = 43200
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching" # the other alarm tells of silence
  alarm_actions       = [var.alarm_topic_arn]
}
