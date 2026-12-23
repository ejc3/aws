# dolphin-family-names.tf
#
# Family's production is to run in the Dolphin account (dolphin-labs-hq/dolphin-labs docs/family/DOLPHIN-ACCOUNT.md). Everybody on
# the dev boxes can be an administrator there (dolphin-bootstrap.tf, "BOX-WIDE GRANT"). This is the first part of what keeps them out
# of Family's production, and it comes before anything of production's exists: nobody can prepare a name, a role or a way in.
#
# Two policies on the Dolphin account, which only this (management) account can change:
#
#   names    What is named family-prod* there is for roles named family-prod-* alone. Only `family-prod-app-terraform`
#            makes or changes such a role. An administrator who makes another role is refused like any other.
#   roles    `family-prod-app-terraform`, and every other family-prod-* role, can be taken on by the jumpbox alone. This is a rule
#            on the role, so it holds whoever rewrites the role's own trust. The Dolphin account's set-up role
#            (OrganizationAccountAccessRole) is the same, and nobody there changes it.
#
# dolphin-region-scp.tf warns that an exemption by role name is a bypass, since an administrator there can rewrite a role's trust and
# take it on. That is why both come together: the first refuses the rewriting, the second the taking on.
#
# ORDER. First who may take the roles on, before there is one. Then the role, with its rights. Then the names. So nobody else can take
# it on early and keep that session. AWS may need some seconds to apply a policy, so the trail is looked at afterwards. AGENTS.md, "Family's production in the Dolphin
# account", has what to look at before and after, and how the role is changed later.
#
# NOT COVERED, and to be closed before production holds data:
#   - what is known by an id and not by a name: networks, databases by their resource id, keys; and account-wide settings and mail;
#   - ecs:DeregisterTaskDefinition and ecs:DescribeTaskDefinition, which AWS ties to no name. So anybody there can read production's
#     task definitions: no secret goes into a plain setting of theirs;
#   - S3 access points with another name on a production bucket: each bucket gets a policy of its own that refuses all but
#     production's roles;
#   - AWS Config's recorder there runs as an ordinary role, so it will not see production's things. It moves to AWS's own role first.
# Neither policy binds AWS's service-linked roles. Service roles that production needs (its task's, its release's) are let in by name
# in the change that makes them.

locals {
  # From inputs alone, so that scripts/test-dolphin-family-names.py renders this block with Terraform's console and checks
  # who may do what, offline. No resource and no data source here.
  dolphin_family_role   = "family-prod-app-terraform"
  dolphin_family_prefix = "arn:aws:iam::${local.dolphin_family_inputs.account}:role"
  dolphin_family_admin  = "${local.dolphin_family_prefix}/${local.dolphin_family_role}"
  dolphin_family_setup  = "${local.dolphin_family_prefix}/OrganizationAccountAccessRole"

  # The places where production's things have names, for the services it will use. Another service is added here before it is used.
  # Roles have rules of their own below: this account's plans have to read them.
  dolphin_family_named = concat(
    ["arn:aws:s3:::family-prod*"],
    [for part in [
      "backup:*:%s:*:family-prod*",
      "cloudwatch:*:%s:*/family-prod*",
      "cloudwatch:*:%s:alarm:family-prod*",
      "dynamodb:*:%s:*/family-prod*",
      "ecr:*:%s:repository/family-prod*",
      "ecs:*:%s:*/family-prod*",
      "events:*:%s:*/family-prod*",
      "kms:*:%s:alias/family-prod*",
      "lambda:*:%s:*/family-prod*",
      "lambda:*:%s:*:family-prod*",
      "logs:*:%s:log-group:/aws/*/family-prod*",
      "logs:*:%s:log-group:/family-prod*",
      "logs:*:%s:log-group:family-prod*",
      "rds:*:%s:*:family-prod*",
      "s3:*:%s:accesspoint/family-prod*",
      "scheduler:*:%s:*/family-prod*",
      "secretsmanager:*:%s:secret:family-prod*",
      "ses:*:%s:*/family-prod*",
      "sns:*:%s:family-prod*",
      "sqs:*:%s:family-prod*",
      "ssm:*:%s:parameter/family-prod*",
    ] : "arn:aws:${format(part, local.dolphin_family_inputs.account)}"],
  )

  dolphin_family_names_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NamesForProductionsOwnRoles"
        Effect    = "Deny"
        Action    = "*"
        Resource  = local.dolphin_family_named
        Condition = { ArnNotLike = { "aws:PrincipalArn" = "${local.dolphin_family_prefix}/family-prod-*" } }
      },
      {
        # Asking for every parameter under "/" would return production's as well: AWS checks the path asked for, and no other.
        Sid       = "NoParametersByTheWholeTree"
        Effect    = "Deny"
        Action    = "ssm:GetParametersByPath"
        Resource  = "arn:aws:ssm:*:${local.dolphin_family_inputs.account}:parameter/"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = "${local.dolphin_family_prefix}/family-prod-*" } }
      },
      {
        # What sets a function off is a thing apart, without the function's name.
        Sid      = "NoTriggerOnProductionsFunctions"
        Effect   = "Deny"
        Action   = ["lambda:CreateEventSourceMapping", "lambda:DeleteEventSourceMapping", "lambda:UpdateEventSourceMapping"]
        Resource = "*"
        Condition = {
          ArnLike    = { "lambda:FunctionArn" = "arn:aws:lambda:*:${local.dolphin_family_inputs.account}:function:family-prod*" }
          ArnNotLike = { "aws:PrincipalArn" = "${local.dolphin_family_prefix}/family-prod-*" }
        }
      },
      {
        # A single task is started by its definition's name, whatever the cluster.
        Sid      = "NobodysTaskInProductionsCluster"
        Effect   = "Deny"
        Action   = ["ecs:RunTask", "ecs:StartTask"]
        Resource = "*"
        Condition = {
          ArnLike    = { "ecs:cluster" = "arn:aws:ecs:*:${local.dolphin_family_inputs.account}:cluster/family-prod*" }
          ArnNotLike = { "aws:PrincipalArn" = "${local.dolphin_family_prefix}/family-prod-*" }
        }
      },
      {
        # And a service of somebody's own must not run production's definition, with its secrets, in a network they pick: AWS checks
        # the name of the service there, and the definition only by this key.
        Sid      = "ProductionsTaskInNobodysService"
        Effect   = "Deny"
        Action   = ["ecs:CreateExpressGatewayService", "ecs:CreateService", "ecs:CreateTaskSet", "ecs:UpdateExpressGatewayService", "ecs:UpdateService"]
        Resource = "*"
        Condition = {
          ArnLike    = { "ecs:task-definition" = "arn:aws:ecs:*:${local.dolphin_family_inputs.account}:task-definition/family-prod*" }
          ArnNotLike = { "aws:PrincipalArn" = "${local.dolphin_family_prefix}/family-prod-*" }
        }
      },
      {
        Sid      = "ProductionsTaskInNobodysDaemon"
        Effect   = "Deny"
        Action   = ["ecs:CreateDaemon", "ecs:UpdateDaemon"]
        Resource = "*"
        Condition = {
          ArnLike    = { "ecs:daemon-task-definition" = "arn:aws:ecs:*:${local.dolphin_family_inputs.account}:daemon-task-definition/family-prod*" }
          ArnNotLike = { "aws:PrincipalArn" = "${local.dolphin_family_prefix}/family-prod-*" }
        }
      },
      {
        # Reading one is open to all, as it is for every role there.
        Sid       = "RolesMadeByTheJumpboxsRoleAlone"
        Effect    = "Deny"
        NotAction = ["iam:Get*", "iam:List*", "iam:PassRole", "sts:*"]
        Resource  = "arn:aws:iam::${local.dolphin_family_inputs.account}:*/family-prod*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.dolphin_family_admin } }
      },
      {
        # Production's own roles may hand one on to a task, as a release does.
        Sid       = "RolesHandedOnByProductionsOwnAlone"
        Effect    = "Deny"
        Action    = "iam:PassRole"
        Resource  = "arn:aws:iam::${local.dolphin_family_inputs.account}:*/family-prod*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = "${local.dolphin_family_prefix}/family-prod-*" } }
      },
      {
        # The way this account sets Dolphin up. It keeps every right there; it just stays as it is.
        Sid       = "TheSetUpRoleStaysAsItIs"
        Effect    = "Deny"
        NotAction = ["iam:Get*", "iam:List*", "sts:*"]
        Resource  = local.dolphin_family_setup
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.dolphin_family_admin } }
      },
    ]
  })

  dolphin_family_roles_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ProductionsRolesForTheJumpbox"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sts:*"
        Resource  = "${local.dolphin_family_prefix}/family-prod-*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.dolphin_family_inputs.jumpbox_role } }
      },
      {
        # Named, not kept out one by one: whoever else is of this account is refused as well. Without this policy nobody is locked
        # out, and this account can always take it off.
        Sid       = "TheSetUpRoleForTheJumpbox"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sts:*"
        Resource  = local.dolphin_family_setup
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.dolphin_family_inputs.jumpbox_role } }
      },
    ]
  })
}

locals {
  dolphin_family_inputs = {
    account      = aws_organizations_account.dolphin.id
    jumpbox_role = aws_iam_role.jumpbox_admin[0].arn
  }
}

resource "aws_iam_role" "dolphin_family_production" {
  provider             = aws.dolphin
  name                 = local.dolphin_family_role
  description          = "Applies Family's production in the Dolphin account. The jumpboxes only (ejc3/aws dolphin-family-names.tf)."
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DesignatedAdministrationInstances"
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.jumpbox_admin[0].arn }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "ec2:SourceInstanceARN" = local.family_admin_instances } }
    }]
  })
  tags       = { Name = local.dolphin_family_role, Managed = "terraform" }
  depends_on = [aws_organizations_policy_attachment.dolphin_family_roles]
  lifecycle { prevent_destroy = true }
}

# Enough to look after itself and to make production's roles. The rest comes with the first thing of production's.
resource "aws_iam_role_policy" "dolphin_family_production" {
  provider = aws.dolphin
  name     = "production-roles"
  role     = aws_iam_role.dolphin_family_production.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ProductionsRolesAndTheirPolicies"
      Effect   = "Allow"
      Action   = "iam:*"
      Resource = "arn:aws:iam::${local.dolphin_family_inputs.account}:*/family-prod*"
    }]
  })
}

# A policy that somebody else put on the role shows in the plan.
resource "aws_iam_role_policies_exclusive" "dolphin_family_production" {
  provider     = aws.dolphin
  role_name    = aws_iam_role.dolphin_family_production.name
  policy_names = [aws_iam_role_policy.dolphin_family_production.name]
}

resource "aws_iam_role_policy_attachments_exclusive" "dolphin_family_production" {
  provider    = aws.dolphin
  role_name   = aws_iam_role.dolphin_family_production.name
  policy_arns = []
}

resource "aws_organizations_policy" "dolphin_family_names" {
  name        = "dolphin-family-names"
  description = "Dolphin: what is named family-prod* is for Family's production roles alone (dolphin-family-names.tf)"
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.dolphin_family_names_policy
  depends_on  = [aws_organizations_organization.security]
  lifecycle {
    precondition {
      condition     = length(local.dolphin_family_names_policy) <= 10240
      error_message = "A service control policy holds 10,240 characters."
    }
  }
}

resource "aws_organizations_policy_attachment" "dolphin_family_names" {
  policy_id = aws_organizations_policy.dolphin_family_names.id
  target_id = aws_organizations_account.dolphin.id
  depends_on = [
    aws_organizations_policy_attachment.dolphin_family_roles,
    aws_iam_role_policies_exclusive.dolphin_family_production,
    aws_iam_role_policy_attachments_exclusive.dolphin_family_production,
  ]
}

resource "aws_organizations_policy" "dolphin_family_roles" {
  name        = "dolphin-family-roles"
  description = "Dolphin: who may take on Family's production roles and the set-up role (dolphin-family-names.tf)"
  type        = "RESOURCE_CONTROL_POLICY"
  content     = local.dolphin_family_roles_policy
  depends_on  = [aws_organizations_organization.security]
  lifecycle {
    precondition {
      condition     = length(local.dolphin_family_roles_policy) <= 5120
      error_message = "A resource control policy holds 5,120 characters."
    }
  }
}

resource "aws_organizations_policy_attachment" "dolphin_family_roles" {
  policy_id = aws_organizations_policy.dolphin_family_roles.id
  target_id = aws_organizations_account.dolphin.id
}
