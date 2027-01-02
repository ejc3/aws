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
    tls = {
      source = "hashicorp/tls"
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
    image          = string # sha256:..., in this module's repository
    runner_version = string # of GitHub's runner in the VMs' image
    # The machines that take jobs: the instance's id, its address in this network, its own ssh key (ssh-ed25519 AAAA..., read on the
    # machine when it is made, never over the network), and `leaving = true` for one that gets no new job.
    # For a move (`moves` below): `cpu`, the kind of its processor, `on_demand = true` for one that AWS never takes back, and `move_key`,
    # the public half of the key that the machine made for itself. The private half stays on it, and is in no state and no parameter.
    machines = list(object({
      id  = string, address = string, host_key = string, leaving = optional(bool, false)
      cpu = optional(string), on_demand = optional(bool, false), move_key = optional(string)
    }))
  })

  # Each becomes a line of a file that sshd or ssh trusts, so a second line or a word too many is refused here.
  validation {
    condition = alltrue([for one in var.keeper.machines : one.move_key == null ? true : (
      can(regex("^ssh-ed25519 [A-Za-z0-9+/]{68}$", one.move_key)) && can(regex("^ssh-ed25519 [A-Za-z0-9+/]{68}$", one.host_key)) &&
    can(regex("^[A-Za-z0-9-]+$", one.id)) && can(cidrnetmask("${one.address}/32")) && one.cpu != null)])
    error_message = "A machine with a move_key has two whole ssh-ed25519 keys without a comment, a plain id, an IPv4 address and its cpu."
  }
  validation {
    condition = length(distinct(concat([for one in var.keeper.machines : one.host_key], compact(var.keeper.machines[*].move_key)))) == (
    length(var.keeper.machines) + length(compact(var.keeper.machines[*].move_key)))
    error_message = "Each machine has a host key and a move_key of its own: no key stands twice in the list."
  }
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

  # On a machine: the account that may do one thing (`machine` below).
  machine_user = "keeper"
  # A volume of the task: ssh reads its key from a file, and the rest of the file system is read-only. The image makes the folder.
  ssh_dir = "/run/keeper"
  # A machine that may be ended carries it.
  machine_tag = { key = "runner-keeper-machine", value = "true" }

  # CONFIG of keeper.cjs, "serve". The registration is asked of the desk by the program in the image.
  config = {
    table    = aws_dynamodb_table.record.name
    region   = local.home
    jit      = ["node", "register.cjs", local.desk, aws_lambda_function.desk.function_name, "{name}"]
    version  = var.keeper.runner_version
    arch     = "ARM64"
    machines = [for one in var.keeper.machines : { for word, value in one : word => value if word != "move_key" }]
    ssh      = { dir = local.ssh_dir, user = local.machine_user }
    end      = ["node", "end.cjs", local.home, aws_security_group.machine.id, "{id}", "{silence}"]
  }

  # The config on descriptor 3, and as the input's two lines the record's key and the key to the machines: no program that the keeper
  # starts inherits either. The keeper writes the second into `ssh_dir`, for ssh.
  start = <<-EOT
    key=$RECORD_KEY machines=$MACHINE_KEY config=$KEEPER_CONFIG
    unset RECORD_KEY MACHINE_KEY KEEPER_CONFIG
    exec node keeper.cjs serve /dev/fd/3 3<<CONFIG <<KEYS
    $config
    CONFIG
    $key
    $machines
    KEYS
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

# ============================================ the way to a machine
# ssh from a keeper to the machine's address in this network. There the key opens one command, `supervisor.cjs ask SOCKET`, for an
# account that is neither root nor the one that jobs run under (dolphin-labs, dolphin-ci/runner/README.md, "A machine"): a thief of
# the key can start and stop VMs there, and has no shell.
resource "tls_private_key" "machine" {
  algorithm = "ED25519"
}

resource "aws_ssm_parameter" "machine_key" {
  provider    = aws.home
  name        = "/${local.name}/machine-key"
  description = "Opens one command on each machine that runs virtual runners. Read by the keepers' start alone"
  type        = "SecureString"
  value       = base64encode(tls_private_key.machine.private_key_openssh)
  tags        = { Name = "${local.name}-machine-key", Project = "dolphin-labs" }
}

# A machine wears this beside its own group. It lets the keepers in and nobody else, and end.cjs ends no machine without it.
resource "aws_security_group" "machine" {
  provider    = aws.home
  name        = "${local.name}-machine"
  description = "Machines of dolphin-labs virtual runners: ssh from the keepers"
  vpc_id      = var.vpc_id
  tags        = { Name = "${local.name}-machine", Project = "dolphin-labs" }
}

resource "aws_vpc_security_group_ingress_rule" "machine" {
  provider                     = aws.home
  security_group_id            = aws_security_group.machine.id
  referenced_security_group_id = aws_security_group.keeper.id
  ip_protocol                  = "tcp"
  from_port                    = 22
  to_port                      = 22
  description                  = "The keepers"
}

# ============================================ from machine to machine
# A VM goes on elsewhere when its machine is taken back (dolphin-labs#14888, dolphin-ci/runner/README.md, "When a machine is taken
# back"): the old machine sends the sealed snapshot by ssh to a neighbour, one with the same kind of processor. Nothing uses it yet.
resource "aws_vpc_security_group_ingress_rule" "move" {
  provider                     = aws.home
  security_group_id            = aws_security_group.machine.id
  referenced_security_group_id = aws_security_group.machine.id
  ip_protocol                  = "tcp"
  from_port                    = 22
  to_port                      = 22
  description                  = "A VM that moves"
}

resource "aws_vpc_security_group_egress_rule" "move" {
  provider                     = aws.home
  security_group_id            = aws_security_group.machine.id
  referenced_security_group_id = aws_security_group.machine.id
  ip_protocol                  = "tcp"
  from_port                    = 22
  to_port                      = 22
  description                  = "A VM that moves"
}

locals {
  # Owns nothing on a machine but the folder that `receive` writes to: it adds sealed parts there, and can read and start nothing.
  move_user    = "mover"
  move_command = "/opt/node/bin/node /opt/runner/move.cjs receive /mnt/fcvm-btrfs/move-in"

  neighbours = { for one in var.keeper.machines : one.id => [
    for other in var.keeper.machines : other if other.id != one.id && other.move_key != null && other.cpu == one.cpu
  ] if one.move_key != null }

  # A security group cannot tell a machine from its VMs, whose packets leave with the machine's address. They leave from a process of
  # an account that is not root, and the supervisor, which opens the way to a neighbour, is root. So each machine loads this, and a
  # job in a VM has no ssh to anywhere, over IPv4 or IPv6.
  move_nftables = <<-EOT
    table inet runner-moves
    delete table inet runner-moves
    table inet runner-moves {
      chain out {
        type filter hook output priority filter; policy accept;
        tcp dport 22 meta skuid != 0 reject with tcp reset
      }
      chain through {
        type filter hook forward priority filter; policy accept;
        tcp dport 22 reject with tcp reset
      }
    }
  EOT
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
    rules = [{
      rulePriority = 1
      description  = "The last ten"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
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

# What the program itself may do: its table, one registration at a time, and the end of a machine that carries the tag. Not the App's
# key. EC2 cannot bind the right to end to a security group, so that half of the rule is end.cjs's: it looks at the machine first, and
# leaves one alone that is not in the group `machine`.
resource "aws_iam_role" "keeper" {
  name               = local.name
  description        = "The keeper of dolphin-labs' virtual runners: its table, asking the desk for a registration, ending its machines"
  assume_role_policy = local.task_trust
  tags               = { Name = local.name, Project = "dolphin-labs" }
}

resource "aws_iam_role_policy" "keeper" {
  name = "own-table-registrations-and-machines"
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
      # EC2 gives these two for all of a region or not at all.
      {
        Sid       = "LookAtMachines"
        Effect    = "Allow"
        Action    = ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.home } }
      },
      {
        Sid       = "EndAMachine"
        Effect    = "Allow"
        Action    = "ec2:TerminateInstances"
        Resource  = "arn:aws:ec2:${local.home}:${var.account_id}:instance/*"
        Condition = { StringEquals = { "aws:ResourceTag/${local.machine_tag.key}" = local.machine_tag.value } }
      },
    ]
  })
}

# What ECS does before the program runs. The program cannot take this role.
resource "aws_iam_role" "start" {
  name               = "${local.name}-start"
  description        = "ECS starting a keeper: its image, its two keys, its log"
  assume_role_policy = local.task_trust
  tags               = { Name = "${local.name}-start", Project = "dolphin-labs" }
}

resource "aws_iam_role_policy" "start" {
  name = "image-keys-and-log"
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
      {
        Sid      = "Keys"
        Effect   = "Allow"
        Action   = "ssm:GetParameters"
        Resource = [aws_ssm_parameter.record_key.arn, aws_ssm_parameter.machine_key.arn]
      },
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

# Nothing comes in. Out: GitHub and AWS, and ssh to the machines.
resource "aws_security_group" "keeper" {
  provider    = aws.home
  name        = local.name
  description = "Keepers of dolphin-labs virtual runners: no inbound, outbound HTTPS and ssh to the machines"
  vpc_id      = var.vpc_id
  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "GitHub and AWS"
  }
  egress {
    from_port       = 22
    to_port         = 22
    protocol        = "tcp"
    security_groups = [aws_security_group.machine.id]
    description     = "The machines"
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
    secrets = [
      { name = "RECORD_KEY", valueFrom = aws_ssm_parameter.record_key.arn },
      { name = "MACHINE_KEY", valueFrom = aws_ssm_parameter.machine_key.arn },
    ]
    mountPoints = [{ sourceVolume = "ssh", containerPath = local.ssh_dir, readOnly = false }]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.keeper.name
        "awslogs-region"        = local.desk
        "awslogs-stream-prefix" = "keeper"
      }
    }
  }])

  # The task's own, gone with it.
  volume {
    name = "ssh"
  }

  lifecycle {
    precondition {
      condition     = can(regex("^sha256:[0-9a-f]{64}$", var.keeper.image))
      error_message = "The keeper's image is named by its digest, sha256:...: push one first (runner-keeper.tf)."
    }
    precondition {
      condition     = anytrue([for one in var.keeper.machines : !one.leaving]) && var.keeper.runner_version != ""
      error_message = "A keeper without a machine takes jobs that nothing runs: name one that is not leaving, and the runner's version."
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

output "moves" {
  description = "By machine: the lines for its account `user` that let its neighbours' keys run one command, its neighbours' host keys, its neighbours for the supervisor's settings, and the firewall that keeps VMs from ssh"
  value = { for id, others in local.neighbours : id => {
    user            = local.move_user
    authorized_keys = [for other in others : "restrict,command=\"${local.move_command}\" ${other.move_key}"]
    known_hosts     = [for other in others : "${other.id} ${other.host_key}"]
    neighbours      = { for other in others : other.id => { address = other.address, on_demand = other.on_demand } if !other.leaving }
    nftables        = local.move_nftables
  } }
}

output "machine" {
  description = "What a machine needs that takes jobs: its second security group, the tag by which a keeper may end it, and the key that its account `user` lets in, for one command"
  value = {
    security_group_id = aws_security_group.machine.id
    tag               = local.machine_tag
    user              = local.machine_user
    public_key        = trimspace(tls_private_key.machine.public_key_openssh)
  }
}
