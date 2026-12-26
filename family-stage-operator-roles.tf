# family-stage-operator-roles.tf
#
# Two roles in the Family account for work on its staging service (ECS cluster and service `family`), so that nobody takes
# `family-terraform` (AdministratorAccess, for reviewed Terraform applies) to look at a rollout or to test a release:
#
#   family-stage-read     looks: the service, its tasks and rollouts, the image digests, two log groups, and CloudWatch's numbers
#                         (memory, CPU, the database's load) and alarms. It changes nothing.
#   family-stage-release  registers and deregisters task definitions of the family `family`, points that one service at
#                         one of them, and passes only that task's two roles. It reads what it needs for that, no logs.
#
# Neither can itself read a secret, Terraform's state or the database, and neither is in the production account. Staging's outside
# alarms (family-outside.tf) are in this repository's own account, where nextjs-dev-role reads them already.
#
# What IAM can't rule out: whoever says what a task runs can have it use what that task is given. So family-stage-release
# reaches what staging's task can INDIRECTLY, through a task definition of its own: its secrets, its database, its mail. Its
# principals can take `family-terraform` already, so it adds nobody new; it isn't a role to give to anyone who may not see
# those secrets. Two more limits of IAM (AWS's service authorization reference): DeregisterTaskDefinition takes no resource,
# so it covers every family in this account, and `family` is the only one; and UpdateService on that one service can also
# change its count, its deployment settings and its network.
#
# TRUST: nextjs-dev-role, granted by nextjs-dev-fcvm-parity.tf. That is the owner's nextjs-ct container and the host it runs
# on: every member container's session denies sts:AssumeRole (nextjs-ct-user-data.tf, OwnerOnlyRoles).

locals {
  family_stage_operator = {
    account_id = module.family_account.account_id
    region     = var.aws_region
    trusted    = aws_iam_role.nextjs_dev.arn
  }
}

# Everything below uses that one value only: scripts/test-family-stage-operator-roles.py renders this block and decides requests with it.
locals {
  family_stage_ecs     = "arn:aws:ecs:${local.family_stage_operator.region}:${local.family_stage_operator.account_id}"
  family_stage_ecr     = "arn:aws:ecr:${local.family_stage_operator.region}:${local.family_stage_operator.account_id}"
  family_stage_logs    = "arn:aws:logs:${local.family_stage_operator.region}:${local.family_stage_operator.account_id}"
  family_stage_cluster = "${local.family_stage_ecs}:cluster/family"

  family_stage_operator_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OwnersNextjsContainer"
      Effect    = "Allow"
      Principal = { AWS = local.family_stage_operator.trusted }
      Action    = "sts:AssumeRole"
    }]
  })

  family_stage_see_the_service = [
    {
      Sid    = "SeeTheServiceAndItsRollouts"
      Effect = "Allow"
      Action = [
        "ecs:DescribeServices", "ecs:ListServiceDeployments", "ecs:DescribeServiceDeployments",
        "ecs:DescribeServiceRevisions", "ecs:DescribeTasks",
      ]
      Resource = [
        "${local.family_stage_ecs}:service/family/family",
        "${local.family_stage_ecs}:service-deployment/family/family/*",
        "${local.family_stage_ecs}:service-revision/family/family/*",
        "${local.family_stage_ecs}:task/family/*",
      ]
    },
    {
      Sid       = "ListItsTasks"
      Effect    = "Allow"
      Action    = "ecs:ListTasks"
      Resource  = "*"
      Condition = { ArnEquals = { "ecs:cluster" = local.family_stage_cluster } }
    },
    {
      # Neither takes a resource. A task definition only names its `secrets`; its plain `environment` values can be read.
      Sid       = "ReadTaskDefinitions"
      Effect    = "Allow"
      Action    = ["ecs:DescribeTaskDefinition", "ecs:ListTaskDefinitions"]
      Resource  = "*"
      Condition = { StringEquals = { "aws:RequestedRegion" = local.family_stage_operator.region } }
    },
    {
      Sid      = "ReadImageDigests"
      Effect   = "Allow"
      Action   = "ecr:DescribeImages"
      Resource = "${local.family_stage_ecr}:repository/family/*"
    },
  ]

  family_stage_read_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(local.family_stage_see_the_service, [{
      # The task's three containers, and the function that starts a release (family-stage-api.tf). Not the database's logs.
      Sid    = "ReadItsLogs"
      Effect = "Allow"
      Action = ["logs:DescribeLogStreams", "logs:FilterLogEvents", "logs:GetLogEvents"]
      Resource = [
        "${local.family_stage_logs}:log-group:/family/nonprod:*",
        "${local.family_stage_logs}:log-group:/aws/lambda/family-stage-api-release:*",
      ]
      }, {
      # Takes no resource: every metric of this account in this Region. Numbers only, no row, log line or name of a person.
      Sid       = "ReadItsNumbers"
      Effect    = "Allow"
      Action    = "cloudwatch:GetMetricData"
      Resource  = "*"
      Condition = { StringEquals = { "aws:RequestedRegion" = local.family_stage_operator.region } }
      }, {
      # Which alarms there are, and whether one is on. Asked by the start of a name, it is decided for all of them at once.
      Sid      = "ReadTheAlarms"
      Effect   = "Allow"
      Action   = "cloudwatch:DescribeAlarms"
      Resource = "arn:aws:cloudwatch:${local.family_stage_operator.region}:${local.family_stage_operator.account_id}:alarm:*"
    }])
  })

  family_stage_release_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(local.family_stage_see_the_service, [
      {
        Sid      = "RegisterItsTaskDefinitions"
        Effect   = "Allow"
        Action   = "ecs:RegisterTaskDefinition"
        Resource = "${local.family_stage_ecs}:task-definition/family:*"
      },
      {
        Sid       = "DeregisterTaskDefinitions"
        Effect    = "Allow"
        Action    = "ecs:DeregisterTaskDefinition"
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.family_stage_operator.region } }
      },
      {
        # Only to a revision of its own family, and never with a shell into the task (ECS Exec).
        Sid      = "PointTheServiceAtOne"
        Effect   = "Allow"
        Action   = "ecs:UpdateService"
        Resource = "${local.family_stage_ecs}:service/family/family"
        Condition = {
          ArnLikeIfExists      = { "ecs:task-definition" = "${local.family_stage_ecs}:task-definition/family:*" }
          StringEqualsIfExists = { "ecs:enable-execute-command" = "false" }
        }
      },
      {
        # The task's own two roles (dolphin-labs apps/family/infra/modules/app/iam.tf), to a task and to nothing else.
        Sid    = "PassTheTasksTwoRoles"
        Effect = "Allow"
        Action = "iam:PassRole"
        Resource = [
          "arn:aws:iam::${local.family_stage_operator.account_id}:role/family-task",
          "arn:aws:iam::${local.family_stage_operator.account_id}:role/family-task-execution",
        ]
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
    ])
  })
}

resource "aws_iam_role" "family_stage_read" {
  provider             = aws.family
  name                 = "family-stage-read"
  description          = "Reads Family's staging service: tasks, rollouts, image digests, logs. Changes nothing (ejc3/aws family-stage-operator-roles.tf)."
  max_session_duration = 3600
  assume_role_policy   = local.family_stage_operator_trust
  tags                 = { Name = "family-stage-read", Managed = "terraform" }
}

resource "aws_iam_role_policy" "family_stage_read" {
  provider = aws.family
  name     = "read-family-staging"
  role     = aws_iam_role.family_stage_read.id
  policy   = local.family_stage_read_policy
}

resource "aws_iam_role" "family_stage_release" {
  provider             = aws.family
  name                 = "family-stage-release"
  description          = "Registers Family staging's task definitions and points its one service at them (ejc3/aws family-stage-operator-roles.tf)."
  max_session_duration = 3600
  assume_role_policy   = local.family_stage_operator_trust
  tags                 = { Name = "family-stage-release", Managed = "terraform" }
}

resource "aws_iam_role_policy" "family_stage_release" {
  provider = aws.family
  name     = "release-family-staging"
  role     = aws_iam_role.family_stage_release.id
  policy   = local.family_stage_release_policy
}
