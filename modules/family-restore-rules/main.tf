# Who may do what with the tasks that restore a Family environment: the key directory's runner and the database's own restore (dolphin-labs
# docs/family/RESTORE-RUNNER.md, "The record of a run, and the alarm"). One organization rule, set from the management account on the account
# that runs them. It gives nobody a right: what each role may do is in its own policy, and this keeps everybody else out, administrators included.
# The recovery key has rules of its own (modules/family-recovery-key), and this repeats none of them. README, "Family's restores: who may start one".

terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
    }
  }
}

variable "name" {
  type        = string
  description = "The environment's prefix."
  validation {
    condition     = can(regex("^family-(stage|prod|practice)$", var.name))
    error_message = "name must be family-stage, family-prod or family-practice."
  }
}

variable "account_id" {
  type        = string
  description = "The account that runs the restores: Family's staging account for staging, the backup account for production."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "region" {
  type = string
}

variable "apply_role" {
  type        = string
  description = "The role this repository applies with there. It registers what may run and says which image, and starts no task at all in this account."
  validation {
    condition     = can(regex("^[A-Za-z0-9+=,.@_-]{1,64}$", var.apply_role))
    error_message = "The role's name alone, without a path."
  }
}

variable "person_role" {
  type        = string
  description = "The owner's own role for a restore. It starts a task and attaches to it, and never registers one."
  validation {
    condition     = can(regex("^[A-Za-z0-9+=,.@_-]{1,64}$", var.person_role))
    error_message = "The role's name alone, without a path: a role of this account, and none that a sign-in service makes and changes."
  }
  validation {
    condition     = var.person_role != var.apply_role
    error_message = "Whoever decides what runs must not be who starts it."
  }
}

variable "cluster" {
  type        = string
  description = "The cluster that is for restores alone."
  validation {
    condition     = can(regex("^[A-Za-z][A-Za-z0-9_-]{0,254}$", var.cluster))
    error_message = "The cluster's name alone."
  }
}

variable "tasks" {
  type        = map(string)
  description = "Each restore's task definition, by its family, and its task role."
  validation {
    condition     = length(var.tasks) > 0 && length(distinct(values(var.tasks))) == length(var.tasks)
    error_message = "At least one task, each with a role of its own."
  }
  validation {
    condition     = alltrue([for family, role in var.tasks : can(regex("^[A-Za-z0-9_-]{1,255}$", family)) && can(regex("^[A-Za-z0-9+=,.@_-]{1,64}$", role))])
    error_message = "Names alone, without a revision or a path."
  }
}

variable "execution_role" {
  type        = string
  description = "The role with which AWS starts the tasks and fetches their images."
  validation {
    condition     = can(regex("^[A-Za-z0-9+=,.@_-]{1,64}$", var.execution_role))
    error_message = "The role's name alone, without a path."
  }
}

variable "image_parameter" {
  type        = string
  description = "The parameter, without its leading slash, that says which image the approval function accepts."
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", var.image_parameter))
    error_message = "The parameter's name without its leading slash: with one, the rule would protect nothing."
  }
}

variable "alarm" {
  type        = object({ rules = list(string), topic = string })
  description = "The event rules that tell of each use, and their topic, all in this account and Region."
  validation {
    condition     = length(var.alarm.rules) > 0 && alltrue([for name in concat(var.alarm.rules, [var.alarm.topic]) : can(regex("^[A-Za-z0-9_.-]+$", name))])
    error_message = "No restore without somebody to tell: at least one rule and the topic, by their names alone."
  }
}

variable "rules_on" {
  type        = bool
  default     = true
  description = "Whether the rule is on the account. Off only while a reviewed change of what it protects is applied."
}

locals {
  here   = "${var.region}:${var.account_id}"
  role   = "arn:aws:iam::${var.account_id}:role/"
  apply  = "${local.role}${var.apply_role}"
  person = "${local.role}${var.person_role}"
  # Each with and without a revision: whoever names none gets the newest.
  definitions = flatten([for family in keys(var.tasks) : [for end in ["", ":*"] : "arn:aws:ecs:${local.here}:task-definition/${family}${end}"]])
  # A service may name one by its ARN or by its name.
  named = concat(local.definitions, flatten([for family in keys(var.tasks) : [family, "${family}:*"]]))
  role_changes = [
    "iam:AttachRolePolicy", "iam:CreateRole", "iam:DeleteRole", "iam:DeleteRolePermissionsBoundary", "iam:DeleteRolePolicy", "iam:DetachRolePolicy",
    "iam:PutRolePermissionsBoundary", "iam:PutRolePolicy", "iam:TagRole", "iam:UntagRole", "iam:UpdateAssumeRolePolicy", "iam:UpdateRole*",
  ]
  task_roles = [for family in keys(var.tasks) : "${local.role}${var.tasks[family]}"]
  cluster    = "arn:aws:ecs:${local.here}:cluster/${var.cluster}"
  parameter  = "arn:aws:ssm:${local.here}:parameter/${var.image_parameter}"
  rules      = [for rule in var.alarm.rules : "arn:aws:events:${local.here}:rule/${rule}"]
  topic      = "arn:aws:sns:${local.here}:${var.alarm.topic}"
  rule = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyTheApplySaysWhatRuns"
        Effect    = "Deny"
        Action    = ["ecs:DeleteTaskDefinitions", "ecs:RegisterTaskDefinition"]
        Resource  = local.definitions
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.apply } }
      },
      {
        Sid       = "OnlyTheApplySaysWhichImage"
        Effect    = "Deny"
        Action    = ["ssm:DeleteParameter", "ssm:DeleteParameters", "ssm:LabelParameterVersion", "ssm:PutParameter", "ssm:UnlabelParameterVersion"]
        Resource  = local.parameter
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.apply } }
      },
      {
        Sid       = "OnlyThePersonStarts"
        Effect    = "Deny"
        Action    = ["ecs:RunTask", "ecs:StartTask"]
        Resource  = local.definitions
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.person } }
      },
      {
        # whatever its definition is called, since the restores' roles are the applying role's to pass
        Sid       = "WhoeverSaysWhatRunsStartsNothing"
        Effect    = "Deny"
        Action    = ["ecs:RunTask", "ecs:StartTask", "sts:AssumeRole"]
        Resource  = ["arn:aws:ecs:${local.here}:task-definition/*", local.person]
        Condition = { ArnEquals = { "aws:PrincipalArn" = local.apply } }
      },
      {
        Sid       = "NothingElseRunsInTheRestoresCluster"
        Effect    = "Deny"
        Action    = ["ecs:RunTask", "ecs:StartTask"]
        Resource  = "*"
        Condition = { ArnEquals = { "ecs:cluster" = local.cluster }, ArnNotEquals = { "aws:PrincipalArn" = local.person } }
      },
      {
        Sid       = "InTheOneCluster"
        Effect    = "Deny"
        Action    = ["ecs:RunTask", "ecs:StartTask"]
        Resource  = local.definitions
        Condition = { ArnNotEquals = { "ecs:cluster" = local.cluster } }
      },
      {
        Sid       = "AndNoServiceKeepsOneRunning"
        Effect    = "Deny"
        Action    = ["ecs:CreateExpressGatewayService", "ecs:CreateService", "ecs:CreateTaskSet", "ecs:UpdateExpressGatewayService", "ecs:UpdateService"]
        Resource  = "*"
        Condition = { StringLike = { "ecs:task-definition" = local.named } }
      },
      {
        Sid       = "OnlyThePersonAttaches"
        Effect    = "Deny"
        Action    = "ecs:ExecuteCommand"
        Resource  = [local.cluster, "arn:aws:ecs:${local.here}:task/${var.cluster}/*"]
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.person } }
      },
      {
        # Session Manager's own way to a container, on every cluster of the account: attaching is ECS's alone.
        Sid      = "NobodyAttachesPastEcs"
        Effect   = "Deny"
        Action   = "ssm:StartSession"
        Resource = "arn:aws:ecs:${local.here}:task/*"
      },
      {
        # Whether a session is recorded is a setting of the cluster. And no machine of anybody's joins it: a restore runs on Fargate.
        Sid      = "TheClusterStaysAsItIs"
        Effect   = "Deny"
        Action   = ["ecs:DeleteCluster", "ecs:PutClusterCapacityProviders", "ecs:RegisterContainerInstance", "ecs:UpdateCluster", "ecs:UpdateClusterSettings"]
        Resource = local.cluster
      },
      {
        Sid       = "OnlyThoseTwoPassTheRoles"
        Effect    = "Deny"
        Action    = "iam:PassRole"
        Resource  = local.task_roles
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = [local.apply, local.person] } }
      },
      {
        Sid       = "AndOnlyToATask"
        Effect    = "Deny"
        Action    = "iam:PassRole"
        Resource  = local.task_roles
        Condition = { StringNotEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      {
        Sid      = "TheRolesStayAsTheyAre"
        Effect   = "Deny"
        Action   = local.role_changes
        Resource = concat(local.task_roles, [local.person, "${local.role}${var.execution_role}"])
      },
      {
        Sid       = "NobodyElseChangesTheApplyingRole"
        Effect    = "Deny"
        Action    = local.role_changes
        Resource  = local.apply
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.apply } }
      },
      {
        Sid      = "TheAlarmStays"
        Effect   = "Deny"
        Action   = ["events:DeleteRule", "events:DisableRule", "events:PutRule", "events:PutTargets", "events:RemoveTargets"]
        Resource = local.rules
      },
      {
        Sid    = "AndItsWayToTheOwner"
        Effect = "Deny"
        Action = [
          "sns:AddPermission", "sns:DeleteTopic", "sns:PutDataProtectionPolicy", "sns:RemovePermission", "sns:SetSubscriptionAttributes", "sns:SetTopicAttributes",
          "sns:Unsubscribe",
        ]
        Resource = [local.topic, "${local.topic}:*"]
      },
    ]
  })
}

resource "aws_organizations_policy" "restores" {
  name        = "${var.name}-restores"
  description = "${var.name}: who may register, start and attach to a restore, and that each use is told (ejc3/aws modules/family-restore-rules)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.rule
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(local.rule) <= 10240
      error_message = "Organizations allows a rule of 10,240 characters."
    }
  }
}

resource "aws_organizations_policy_attachment" "restores" {
  count     = var.rules_on ? 1 : 0
  policy_id = aws_organizations_policy.restores.id
  target_id = var.account_id
}
