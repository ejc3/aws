# dolphin-family-names.tf
#
# Family's production is to run in the Dolphin account (dolphin-labs-hq/dolphin-labs docs/family/DOLPHIN-ACCOUNT.md). Everybody on
# the dev boxes can be an administrator there (dolphin-bootstrap.tf, "BOX-WIDE GRANT"). This is the first part of what keeps them out
# of Family's production, and it comes before anything of production's exists: nobody can prepare a name, a role or a way in.
#
# Two policies on the Dolphin account, which only this (management) account can change:
#
#   names    Whatever is named family-prod* there is for roles named family-prod-* alone. Only `family-prod-app-terraform`
#            makes or changes such a role. An administrator who makes another role is refused like any other.
#   roles    `family-prod-app-terraform`, and every other family-prod-* role, can be taken on by the jumpbox alone. This is a rule
#            on the role, so it holds whoever rewrites the role's own trust. The Dolphin account's set-up role
#            (OrganizationAccountAccessRole) is the same: this account's administration alone, and nobody changes it.
#
# dolphin-region-scp.tf warns that an exemption by role name is a bypass, since an administrator there can rewrite a role's trust and
# take it on. That is why both come together: the first refuses the rewriting, the second the taking on.
#
# Not in here yet, and needed before production holds data: production's network, database and keys, which are known by ids and not
# by name, account-wide settings, and mail. Neither policy binds AWS's service-linked roles. Service roles that production needs
# (its task's, its release's) are let in by name in the change that makes them.
#
# ORDER. The role first, through the set-up role; then the two policies, which refuse that way from then on. Afterwards the role is
# changed only by itself, or by taking the names policy off for that apply. Before the first apply, look at whom the set-up role
# trusts (ejc3/aws#1511): this freezes it as it is.

locals {
  # From inputs alone, so that scripts/test-dolphin-family-names.py renders this block with Terraform's console and checks
  # who may do what, offline. No resource and no data source here.
  dolphin_family_role   = "family-prod-app-terraform"
  dolphin_family_prefix = "arn:aws:iam::${local.dolphin_family_inputs.account}:role"
  dolphin_family_admin  = "${local.dolphin_family_prefix}/${local.dolphin_family_role}"
  dolphin_family_setup  = "${local.dolphin_family_prefix}/OrganizationAccountAccessRole"

  # Every place a thing of production's has a name. One without a name (a network, a key) is not reached by this. Roles have
  # rules of their own below: this account's plans have to read them.
  dolphin_family_named = concat(
    ["arn:aws:s3:::family-prod*"],
    [for part in [
      "backup:*:%s:backup-vault:family-prod*",
      "cloudwatch:*:%s:alarm:family-prod*",
      "dynamodb:*:%s:table/family-prod*",
      "ecr:*:%s:repository/family-prod*",
      "ecs:*:%s:*/family-prod*",
      "events:*:%s:*/family-prod*",
      "kms:*:%s:alias/family-prod*",
      "lambda:*:%s:*:family-prod*",
      "logs:*:%s:log-group:/aws/*/family-prod*",
      "logs:*:%s:log-group:/family-prod*",
      "logs:*:%s:log-group:family-prod*",
      "rds:*:%s:*:family-prod*",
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
        # Whoever is not of this account at all, Dolphin's own administrators first of all.
        Sid       = "TheSetUpRoleForThisAccount"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sts:*"
        Resource  = local.dolphin_family_setup
        Condition = { StringNotEquals = { "aws:PrincipalAccount" = local.dolphin_family_inputs.management_account } }
      },
      {
        # And not the dev boxes' roles, which are of this account.
        Sid       = "TheSetUpRoleNotForTheDevBoxes"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sts:*"
        Resource  = local.dolphin_family_setup
        Condition = { ArnEquals = { "aws:PrincipalArn" = local.dolphin_family_inputs.dev_roles } }
      },
    ]
  })
}

locals {
  dolphin_family_inputs = {
    account            = aws_organizations_account.dolphin.id
    management_account = data.aws_caller_identity.current.account_id
    jumpbox_role       = aws_iam_role.jumpbox_admin[0].arn
    dev_roles          = [aws_iam_role.nextjs_dev.arn, aws_iam_role.dev_server.arn]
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
  tags = { Name = local.dolphin_family_role, Managed = "terraform" }
  lifecycle { prevent_destroy = true }
}

# No rights yet: it gets them with the first thing of production's. Until then it only holds its name.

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
  policy_id  = aws_organizations_policy.dolphin_family_names.id
  target_id  = aws_organizations_account.dolphin.id
  depends_on = [aws_iam_role.dolphin_family_production, aws_organizations_policy_attachment.dolphin_family_roles]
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
  policy_id  = aws_organizations_policy.dolphin_family_roles.id
  target_id  = aws_organizations_account.dolphin.id
  depends_on = [aws_iam_role.dolphin_family_production]
}
