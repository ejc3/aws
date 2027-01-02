mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111122223333:role/example-release" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-west-1:111122223333:rule/family-prod-snapshot-expiry" }
  }
  mock_resource "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::111122223333:oidc-provider/token.actions.githubusercontent.com" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-west-1:111122223333:function:family-prod-api-release" }
  }
}

# The schedule must invoke expiry and the release workflow must invoke the broker.
override_resource {
  target = aws_lambda_function.snapshots
  values = { arn = "arn:aws:lambda:us-west-1:111122223333:function:family-prod-snapshot-expiry" }
}

# Distinct ARNs, so a policy that names the wrong table fails.
override_resource {
  target = aws_dynamodb_table.stage_tested
  values = { arn = "arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-stage-tested" }
}
override_resource {
  target = aws_dynamodb_table.journal
  values = { arn = "arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-release" }
}

mock_provider "aws" {
  alias = "stage"
}
mock_provider "github" {}
mock_provider "archive" {}

variables {
  alarm_topic_arn    = "arn:aws:sns:us-west-1:111122223333:example-alerts"
  region             = "us-west-1"
  account_id         = "111122223333"
  staging_account_id = "333322221111"
  staging_oidc_arn   = "arn:aws:iam::333322221111:oidc-provider/token.actions.githubusercontent.com"
}

run "production_assumption_requires_exact_main_workflow_and_environment" {
  command = apply

  assert {
    condition = one(jsondecode(aws_iam_role.deploy.assume_role_policy).Statement).Condition.StringEquals == jsondecode(jsonencode({
      "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
      "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-prod"
      "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
      "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-deploy-api-prod.yml@refs/heads/main"
    }))
    error_message = "Production trust widened or no longer matches the immutable main workflow identity."
  }

  assert {
    condition = (
      length(github_repository_environment.production.reviewers) == 0 &&
      coalesce(github_repository_environment.production.wait_timer, 0) == 0 &&
      github_repository_environment.production.deployment_branch_policy[0].custom_branch_policies &&
      !github_repository_environment.production.deployment_branch_policy[0].protected_branches &&
      github_repository_environment_deployment_policy.production_main.branch_pattern == "main"
    )
    error_message = "The production environment must allow only main with no required reviewer or wait timer."
  }
}

# Reads each trust policy as STS does: a statement allows a token when every claim it lists
# matches. A dropped claim, an extra value, a wildcard operator or a second statement lets at
# least one of these tokens in.
run "only_the_main_release_workflow_in_its_environment_can_assume_a_release_role" {
  command = apply

  assert {
    condition = alltrue(flatten([
      for role in [
        { policy = aws_iam_role.deploy.assume_role_policy, workflow = "family-deploy-api-prod.yml", environment = "family-prod" },
        { policy = aws_iam_role.stage_pull.assume_role_policy, workflow = "family-deploy-api-prod.yml", environment = "family-prod" },
        { policy = aws_iam_role.stage_attest.assume_role_policy, workflow = "family-deploy-api.yml", environment = "family-stage-proof" },
        ] : [
        for token in [
          { allowed = true, claims = {} },
          # A pull request, with and without the environment, and one running main's copy of the workflow.
          { allowed = false, claims = { sub = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:pull_request", ref = "refs/pull/7/merge", job_workflow_ref = "dolphin-labs-hq/dolphin-labs/.github/workflows/${role.workflow}@refs/pull/7/merge" } },
          { allowed = false, claims = { ref = "refs/pull/7/merge", job_workflow_ref = "dolphin-labs-hq/dolphin-labs/.github/workflows/${role.workflow}@refs/pull/7/merge" } },
          { allowed = false, claims = { ref = "refs/pull/7/merge" } },
          # Another branch or a tag, with its own copy of the workflow and with main's.
          { allowed = false, claims = { ref = "refs/heads/preview", job_workflow_ref = "dolphin-labs-hq/dolphin-labs/.github/workflows/${role.workflow}@refs/heads/preview" } },
          { allowed = false, claims = { ref = "refs/heads/preview" } },
          { allowed = false, claims = { ref = "refs/heads/main-2" } },
          { allowed = false, claims = { ref = "refs/tags/main" } },
          { allowed = false, claims = { job_workflow_ref = "dolphin-labs-hq/dolphin-labs/.github/workflows/${role.workflow}@refs/heads/preview" } },
          # Another workflow on main that names the environment, and a job outside it.
          { allowed = false, claims = { job_workflow_ref = "dolphin-labs-hq/dolphin-labs/.github/workflows/other.yml@refs/heads/main" } },
          { allowed = false, claims = { job_workflow_ref = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-deploy-web.yml@refs/heads/main" } },
          { allowed = false, claims = { sub = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:ref:refs/heads/main" } },
          { allowed = false, claims = { sub = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-stage" } },
          # Another repository, including one that reuses the name, and another audience.
          { allowed = false, claims = { sub = "repo:dolphin-labs-hq@316189183/other@111:environment:${role.environment}" } },
          { allowed = false, claims = { sub = "repo:dolphin-labs-hq@316189183/dolphin-labs@111:environment:${role.environment}" } },
          { allowed = false, claims = { aud = "example.com" } },
          ] : token.allowed == anytrue([
            for statement in jsondecode(role.policy).Statement : statement.Effect == "Allow" && alltrue([
              for claim, wanted in try(statement.Condition.StringEquals, {}) : contains(flatten([wanted]), lookup(merge({
                aud              = "sts.amazonaws.com"
                sub              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:${role.environment}"
                ref              = "refs/heads/main"
                job_workflow_ref = "dolphin-labs-hq/dolphin-labs/.github/workflows/${role.workflow}@refs/heads/main"
              }, token.claims), trimprefix(claim, "token.actions.githubusercontent.com:"), ""))
            ])
        ])
      ]
    ]))
    error_message = "A pull request, another branch, another workflow, another environment or another repository can assume a release role, or the release workflow cannot."
  }

  assert {
    condition = alltrue([
      for role, provider in {
        (aws_iam_role.deploy.assume_role_policy)       = aws_iam_openid_connect_provider.github.arn
        (aws_iam_role.stage_attest.assume_role_policy) = aws_iam_openid_connect_provider.github.arn
        (aws_iam_role.stage_pull.assume_role_policy)   = var.staging_oidc_arn
      } :
      one(jsondecode(role).Statement).Action == "sts:AssumeRoleWithWebIdentity" &&
      join(",", keys(one(jsondecode(role).Statement).Principal)) == "Federated" &&
      one(jsondecode(role).Statement).Principal.Federated == provider
    ])
    error_message = "Only GitHub's OIDC provider may be trusted by a release role."
  }
}

run "the_production_workflow_and_stage_smoke_cannot_do_each_others_work" {
  command = apply

  assert {
    condition = one(jsondecode(aws_iam_role.stage_attest.assume_role_policy).Statement).Condition.StringEquals == jsondecode(jsonencode({
      "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
      "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-stage-proof"
      "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
      "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-deploy-api.yml@refs/heads/main"
    }))
    error_message = "Only the main staging deploy workflow may attest the staging smoke."
  }

  assert {
    condition = (
      one(jsondecode(aws_iam_role_policy.stage_attest.policy).Statement).Action == "dynamodb:PutItem" &&
      one(jsondecode(aws_iam_role_policy.stage_attest.policy).Statement).Resource == aws_dynamodb_table.stage_tested.arn &&
      github_repository_environment_deployment_policy.stage_proof_main.branch_pattern == "main" &&
      !can(regex("dynamodb:PutItem|\"ecs:[^D]|iam:|secretsmanager:|kms:", aws_iam_role_policy.deploy.policy))
    )
    error_message = "The staging workflow must only attest, and the production workflow must not attest or update ECS directly."
  }

  assert {
    condition = (
      one(jsondecode(aws_iam_role.stage_pull.assume_role_policy).Statement).Principal.Federated == var.staging_oidc_arn &&
      one(jsondecode(aws_iam_role.stage_pull.assume_role_policy).Statement).Condition.StringEquals == one(jsondecode(aws_iam_role.deploy.assume_role_policy).Statement).Condition.StringEquals &&
      !can(regex("ecr:PutImage|ecr:Delete|ecs:|iam:", aws_iam_role_policy.stage_pull.policy)) &&
      strcontains(aws_iam_role_policy.stage_pull.policy, "arn:aws:ecr:us-west-1:333322221111:repository/family/api")
    )
    error_message = "The production workflow's staging credentials must read only the staging API repository."
  }
}

run "the_broker_can_only_roll_family_production_and_cannot_read_secrets" {
  command = apply

  assert {
    condition = one([
      for s in jsondecode(aws_iam_role_policy.release.policy).Statement : s
      if try(s.Action == "ecs:UpdateService", false)
      ]) == jsondecode(jsonencode({
        Effect   = "Allow"
        Action   = "ecs:UpdateService"
        Resource = "arn:aws:ecs:us-west-1:111122223333:service/family-prod/family-prod"
        Condition = {
          ArnLike              = { "ecs:task-definition" = "arn:aws:ecs:us-west-1:111122223333:task-definition/family-prod:*" }
          StringEqualsIfExists = { "ecs:enable-execute-command" = "false" }
        }
    }))
    error_message = "The broker's update permission must pin one service and task family."
  }

  assert {
    condition = (
      !can(regex("secretsmanager:|kms:|ecr:PutImage|iam:Create|ecs:RunTask", aws_iam_role_policy.release.policy)) &&
      aws_lambda_function.release.reserved_concurrent_executions == 1
    )
    error_message = "The release broker changes task revisions only and serializes invocations."
  }

  assert {
    condition = alltrue([
      for action in ["ecs:RegisterTaskDefinition", "ecs:TagResource"] :
      toset(one([
        for s in jsondecode(aws_iam_role_policy.release.policy).Statement : s
        if try(s.Action == action, false)
      ]).Condition["ForAllValues:StringEquals"]["aws:TagKeys"]) == toset(["FamilyCommit", "ReleaseBroker"])
      ]) && one([
      for s in jsondecode(aws_iam_role_policy.release.policy).Statement : s
      if try(s.Action == "ecs:TagResource", false)
    ]).Condition.StringEquals["ecs:CreateAction"] == "RegisterTaskDefinition"
    error_message = "The broker cannot mint the owner approval tag or retag a registered revision."
  }
  assert {
    condition = alltrue([
      for table in [aws_dynamodb_table.journal, aws_dynamodb_table.stage_tested] :
      table.deletion_protection_enabled && one(table.point_in_time_recovery).enabled
    ])
    error_message = "The release journal and staging receipts must survive the switch being turned off."
  }
}

# Every action and resource each role is granted, so a new or wider grant has to be added here.
run "each_role_is_granted_exactly_these_actions" {
  command = apply

  assert {
    condition = alltrue([
      for role in [
        {
          policy = aws_iam_role_policy.deploy.policy
          grants = [
            "ecr:GetAuthorizationToken *",
            "ecr:BatchCheckLayerAvailability arn:aws:ecr:us-west-1:111122223333:repository/family-prod/api",
            "ecr:InitiateLayerUpload arn:aws:ecr:us-west-1:111122223333:repository/family-prod/api",
            "ecr:UploadLayerPart arn:aws:ecr:us-west-1:111122223333:repository/family-prod/api",
            "ecr:CompleteLayerUpload arn:aws:ecr:us-west-1:111122223333:repository/family-prod/api",
            "ecr:PutImage arn:aws:ecr:us-west-1:111122223333:repository/family-prod/api",
            "ecr:BatchGetImage arn:aws:ecr:us-west-1:111122223333:repository/family-prod/api",
            "lambda:InvokeFunction arn:aws:lambda:us-west-1:111122223333:function:family-prod-api-release",
            "dynamodb:GetItem arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-stage-tested",
            "ecs:DescribeServices arn:aws:ecs:us-west-1:111122223333:service/family-prod/family-prod",
            "rds:CreateDBSnapshot arn:aws:rds:us-west-1:111122223333:db:family-prod",
            "rds:CreateDBSnapshot arn:aws:rds:us-west-1:111122223333:db:family-prod-r????????-????",
            "rds:CreateDBSnapshot arn:aws:rds:us-west-1:111122223333:snapshot:family-prod-predeploy-*",
            "rds:DescribeDBSnapshots arn:aws:rds:us-west-1:111122223333:db:family-prod",
            "rds:DescribeDBSnapshots arn:aws:rds:us-west-1:111122223333:db:family-prod-r????????-????",
            "rds:DescribeDBSnapshots arn:aws:rds:us-west-1:111122223333:snapshot:family-prod-predeploy-*",
          ]
        },
        {
          policy = aws_iam_role_policy.stage_pull.policy
          grants = [
            "ecr:GetAuthorizationToken *",
            "ecr:BatchGetImage arn:aws:ecr:us-west-1:333322221111:repository/family/api",
            "ecr:GetDownloadUrlForLayer arn:aws:ecr:us-west-1:333322221111:repository/family/api",
            "ecr:DescribeImages arn:aws:ecr:us-west-1:333322221111:repository/family/api",
          ]
        },
        {
          policy = aws_iam_role_policy.stage_attest.policy
          grants = ["dynamodb:PutItem arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-stage-tested"]
        },
        {
          policy = aws_iam_role_policy.release.policy
          grants = [
            "logs:CreateLogStream ${aws_cloudwatch_log_group.release.arn}:*",
            "logs:PutLogEvents ${aws_cloudwatch_log_group.release.arn}:*",
            "dynamodb:GetItem arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-stage-tested",
            "dynamodb:GetItem arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-release",
            "dynamodb:PutItem arn:aws:dynamodb:us-west-1:111122223333:table/family-prod-api-release",
            "ecr:BatchGetImage arn:aws:ecr:us-west-1:111122223333:repository/family-prod/api",
            "ecs:DescribeServices arn:aws:ecs:us-west-1:111122223333:service/family-prod/family-prod",
            "ecs:UpdateService arn:aws:ecs:us-west-1:111122223333:service/family-prod/family-prod",
            "ecs:DescribeTaskDefinition *",
            "ecs:RegisterTaskDefinition arn:aws:ecs:us-west-1:111122223333:task-definition/family-prod:*",
            "ecs:TagResource arn:aws:ecs:us-west-1:111122223333:task-definition/family-prod:*",
            "iam:PassRole arn:aws:iam::111122223333:role/family-prod-task",
            "iam:PassRole arn:aws:iam::111122223333:role/family-prod-task-execution",
          ]
        },
      ] :
      join("\n", sort(distinct(role.grants))) == join("\n", sort(flatten([
        for statement in jsondecode(role.policy).Statement : [
          for action in flatten([statement.Action]) : [
            for resource in flatten([statement.Resource]) : "${action} ${resource}"
          ]
        ]
      ])))
    ])
    error_message = "A release role's permissions changed. Review the grant, then list it here."
  }

  assert {
    condition = alltrue([
      for role in [
        { policy = aws_iam_role_policy.deploy.policy, conditions = {} },
        { policy = aws_iam_role_policy.stage_pull.policy, conditions = {} },
        {
          policy = aws_iam_role_policy.stage_attest.policy
          conditions = {
            "dynamodb:PutItem" = {
              "ForAllValues:StringEquals"  = { "dynamodb:Attributes" = ["commit", "digest", "stage_run_id"] }
              "ForAllValues:StringNotLike" = { "dynamodb:LeadingKeys" = ["dump/*"] }
              StringEqualsIfExists         = { "dynamodb:ReturnValues" = "NONE" }
            }
          }
        },
        {
          policy = aws_iam_role_policy.release.policy
          conditions = {
            "dynamodb:GetItem dynamodb:PutItem" = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["family-prod"] } }
            "ecs:UpdateService" = {
              ArnLike              = { "ecs:task-definition" = "arn:aws:ecs:us-west-1:111122223333:task-definition/family-prod:*" }
              StringEqualsIfExists = { "ecs:enable-execute-command" = "false" }
            }
            "ecs:DescribeTaskDefinition" = { StringEquals = { "aws:RequestedRegion" = "us-west-1" } }
            "ecs:RegisterTaskDefinition" = {
              StringEquals                = { "aws:RequestTag/ReleaseBroker" = "family-prod-api-release" }
              "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FamilyCommit", "ReleaseBroker"] }
            }
            "ecs:TagResource" = {
              StringEquals                = { "ecs:CreateAction" = "RegisterTaskDefinition" }
              "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FamilyCommit", "ReleaseBroker"] }
            }
            "iam:PassRole" = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
          }
        },
      ] :
      jsonencode(role.conditions) == jsonencode({
        for statement in jsondecode(role.policy).Statement :
        join(" ", flatten([statement.Action])) => statement.Condition if can(statement.Condition)
      })
    ])
    error_message = "A condition on a release role's permissions changed."
  }
}

run "old_database_copies_are_deleted_or_reported" {
  command = apply

  variables {
    alarm_topic_arn = "arn:aws:sns:us-west-1:111122223333:family-alerts"
  }

  assert {
    condition = [
      for s in jsondecode(aws_iam_role_policy.snapshots.policy).Statement : [s.Resource, try(s.Condition["ForAllValues:StringEquals"]["aws:TagKeys"], [])]
      if contains(["rds:DeleteDBSnapshot", "rds:AddTagsToResource"], try(tostring(s.Action), ""))
      ] == [
      ["arn:aws:rds:us-west-1:111122223333:snapshot:*", []],
      ["arn:aws:rds:us-west-1:111122223333:snapshot:*", []],
      ["arn:aws:rds:us-west-1:111122223333:snapshot:*", ["family-snapshot-notice", "family-snapshot-checked-hold", "family-snapshot-checked-until"]],
    ]
    error_message = "The cleanup ends snapshots in the primary Region, and writes only its own mark: it cannot hold one."
  }

  assert {
    condition = [for s in jsondecode(aws_iam_role_policy.snapshots.policy).Statement : jsonencode(s.Condition)
      if try(s.Action == "rds:DeleteDBSnapshot", false)] == [for condition in [
        {
          Null                 = { "aws:ResourceTag/family-snapshot-owner-until" = "true" }
          StringEquals         = { "aws:ResourceTag/family-snapshot-checked-until" = "absent" }
          StringEqualsIfExists = { "aws:ResourceTag/family-snapshot-hold" = "$${aws:ResourceTag/family-snapshot-checked-hold}" }
        },
        {
          StringEquals         = { "aws:ResourceTag/family-snapshot-owner-until" = "$${aws:ResourceTag/family-snapshot-checked-until}" }
          StringNotEquals      = { "aws:ResourceTag/family-snapshot-checked-until" = "absent" }
          StringEqualsIfExists = { "aws:ResourceTag/family-snapshot-hold" = "$${aws:ResourceTag/family-snapshot-checked-hold}" }
        },
    ] : jsonencode(condition)]
    error_message = "Every deletion must check the hold reason and owner deadline at authorization time."
  }

  assert {
    condition = join(" ", sort(distinct(flatten([
      for s in jsondecode(aws_iam_role_policy.snapshots.policy).Statement : s.Action
    ])))) == "logs:CreateLogStream logs:PutLogEvents rds:AddTagsToResource rds:DeleteDBSnapshot rds:DescribeDBSnapshots rds:ListTagsForResource"
    error_message = "The cleanup's permissions changed."
  }

  assert {
    condition = (
      aws_cloudwatch_metric_alarm.snapshots.treat_missing_data == "breaching" &&
      aws_cloudwatch_metric_alarm.snapshots.comparison_operator == "LessThanThreshold" &&
      aws_cloudwatch_metric_alarm.snapshots.alarm_actions == toset([var.alarm_topic_arn]) &&
      aws_cloudwatch_event_target.snapshots.arn == aws_lambda_function.snapshots.arn
    )
    error_message = "A day without a clean run must raise the alarm."
  }
}

run "an_old_snapshot_has_somebody_to_be_told_to" {
  command = plan
  variables { alarm_topic_arn = null }
  expect_failures = [var.alarm_topic_arn]
}
