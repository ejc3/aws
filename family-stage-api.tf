# The Family app stack (dolphin-labs-hq/dolphin-labs, apps/family/infra) owns ECR and the ECS task/service.
# GitHub can publish images in family/api. The broker, invoked by CI, owns the ECS update permission.
locals {
  family_api_registry   = "${module.family_account.account_id}.dkr.ecr.${var.aws_region}.amazonaws.com"
  family_api_repository = "arn:aws:ecr:${var.aws_region}:${module.family_account.account_id}:repository/family/api"
  family_api_service    = "arn:aws:ecs:${var.aws_region}:${module.family_account.account_id}:service/family/family"
  family_api_cluster    = "arn:aws:ecs:${var.aws_region}:${module.family_account.account_id}:cluster/family"
  # Family staging's own task definitions, and the two roles its task runs with (dolphin-labs apps/family/infra/modules/app).
  family_api_definitions = "arn:aws:ecs:${var.aws_region}:${module.family_account.account_id}:task-definition/family:*"
  family_api_task_roles = [
    "arn:aws:iam::${module.family_account.account_id}:role/family-task",
    "arn:aws:iam::${module.family_account.account_id}:role/family-task-execution",
  ]
  # The definition that dolphin-labs' Terraform registered last. It writes this together with the definition.
  family_api_settings = "/family/stage-settings"
}

resource "aws_iam_openid_connect_provider" "family_github" {
  provider       = aws.family
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

# TRUST: the Family API deploy workflow in dolphin-labs-hq/dolphin-labs
# (.github/workflows/family-deploy-api.yml), on main, in the `family-stage` GitHub environment
# (docs/MONOREPO-MOVE.md there, phases 5 to 8; constellation's deployer was removed in phase 8). sub is
# GitHub's immutable form (owner and repository ids) with the environment; ref pins main;
# job_workflow_ref narrows the environment to the one workflow file, so another workflow that names
# `family-stage` gets nothing.
resource "aws_iam_role" "family_stage_api_ci" {
  provider = aws.family
  name     = "family-stage-api-ci"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DolphinLabsFamilyDeployApi"
        Effect    = "Allow"
        Principal = { Federated = aws_iam_openid_connect_provider.family_github.arn }
        Action    = "sts:AssumeRoleWithWebIdentity"
        Condition = { StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:family-stage"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-deploy-api.yml@refs/heads/main"
        } }
      },
    ]
  })
}

resource "aws_iam_role_policy" "family_stage_api_ci" {
  provider = aws.family
  role     = aws_iam_role.family_stage_api_ci.id
  name     = "publish-family-stage-api"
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
        Resource = local.family_api_repository
      },
      { Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.family_stage_api_release.arn },
    ]
  })
}

resource "aws_dynamodb_table" "family_stage_api_receipts" {
  provider     = aws.family
  name         = "family-stage-api-receipt"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "stage"
  attribute {
    name = "stage"
    type = "S"
  }
}

resource "aws_cloudwatch_log_group" "family_stage_api_release" {
  provider          = aws.family
  name              = "/aws/lambda/family-stage-api-release"
  retention_in_days = 30
}

resource "aws_iam_role" "family_stage_api_release" {
  provider = aws.family
  name     = "family-stage-api-release"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "family_stage_api_release" {
  provider = aws.family
  name     = "roll-only-family-stage-api"
  role     = aws_iam_role.family_stage_api_release.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.family_stage_api_release.arn}:*" },
      { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:PutImage"], Resource = local.family_api_repository },
      { Effect = "Allow", Action = "ecs:DescribeServices", Resource = local.family_api_service },
      {
        # A release by the moving tag names no definition; every other one names one of Family staging's.
        Effect = "Allow", Action = "ecs:UpdateService", Resource = local.family_api_service
        Condition = {
          ArnLikeIfExists      = { "ecs:task-definition" = local.family_api_definitions }
          StringEqualsIfExists = { "ecs:enable-execute-command" = "false" }
        }
      },
      {
        # Only copies it says are its own, so that they can't pass for Terraform's.
        Effect = "Allow", Action = "ecs:RegisterTaskDefinition", Resource = local.family_api_definitions
        Condition = {
          StringEquals                = { "aws:RequestTag/ReleaseBroker" = "family-stage-api-release" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FamilyCommit", "ReleaseBroker", "SettingsFrom"] }
        }
      },
      {
        Effect = "Allow", Action = "ecs:TagResource", Resource = local.family_api_definitions
        Condition = {
          StringEquals                = { "ecs:CreateAction" = "RegisterTaskDefinition" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FamilyCommit", "ReleaseBroker", "SettingsFrom"] }
        }
      },
      {
        Effect    = "Allow", Action = "iam:PassRole", Resource = local.family_api_task_roles
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      # Which image the running task got for the moving tag, for the one change from the tag to a digest.
      {
        Effect    = "Allow", Action = "ecs:ListTasks", Resource = "*"
        Condition = { ArnEquals = { "ecs:cluster" = local.family_api_cluster } }
      },
      { Effect = "Allow", Action = "ecs:DescribeTasks", Resource = "${replace(local.family_api_cluster, ":cluster/", ":task/")}/*" },
      {
        Effect   = "Allow", Action = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${var.aws_region}:${module.family_account.account_id}:parameter${local.family_api_settings}"
      },
      # DescribeTaskDefinition has no resource-level authorization. Only the broker
      # calls it, for the definitions the service runs or ran.
      {
        Effect    = "Allow", Action = "ecs:DescribeTaskDefinition", Resource = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.aws_region } }
      },
      # Its tags say which commit it is and where its settings come from.
      {
        Effect   = "Allow", Action = "ecs:ListTagsForResource"
        Resource = local.family_api_definitions
      },
      {
        Effect    = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem"], Resource = aws_dynamodb_table.family_stage_api_receipts.arn
        Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["family"] } }
      },
      {
        # The proofs that an older version works on the database a newer one left. It reads them and can't write one.
        Effect    = "Allow", Action = "dynamodb:GetItem", Resource = aws_dynamodb_table.family_stage_api_receipts.arn
        Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = ["runs-on#*"] } }
      },
    ]
  })
}

data "archive_file" "family_stage_api_release" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-stage-api-release.zip"
  source {
    filename = "release.py"
    content  = file("${path.module}/family-stage-api/release.py")
  }
  source {
    filename = "pinned.py"
    content  = file("${path.module}/family-stage-api/pinned.py")
  }
}

resource "aws_lambda_function" "family_stage_api_release" {
  provider                       = aws.family
  function_name                  = "family-stage-api-release"
  role                           = aws_iam_role.family_stage_api_release.arn
  runtime                        = "python3.13"
  handler                        = "release.handler"
  architectures                  = ["arm64"]
  filename                       = data.archive_file.family_stage_api_release.output_path
  source_code_hash               = data.archive_file.family_stage_api_release.output_base64sha256
  timeout                        = 50
  reserved_concurrent_executions = 1
  environment {
    variables = {
      RECEIPT_TABLE      = aws_dynamodb_table.family_stage_api_receipts.name
      REPOSITORY_URI     = "${local.family_api_registry}/family/api"
      SETTINGS_PARAMETER = local.family_api_settings
    }
  }
  depends_on = [aws_iam_role_policy.family_stage_api_release]
}

# The way in for a person or an agent: status, starting the settings Terraform registered, going back one step. main's
# workflow may invoke the function itself, which offers none of these; whoever may invoke only this alias can't choose an
# image. (An IAM resource without the alias doesn't cover the alias, nor the other way round.) Nobody may invoke it yet.
resource "aws_lambda_alias" "family_stage_api_operator" {
  provider         = aws.family
  name             = "operator"
  function_name    = aws_lambda_function.family_stage_api_release.function_name
  function_version = "$LATEST"
}

# ------------------------------------------------------------ settings that were applied and never started
# Once staging is pinned, a Terraform apply registers a definition and starts nothing. Once an hour the function compares it
# with the one that runs, and each release's answer says the same. The alarm goes to the owner by the path of Family
# staging's other alarms (family-outside.tf). /healthz can't say it: the API doesn't know what Terraform has registered.
resource "aws_cloudwatch_event_rule" "family_stage_settings" {
  provider            = aws.family
  name                = "family-stage-settings-look"
  description         = "Asks family-stage-api-release once an hour whether staging runs the settings Terraform registered last."
  schedule_expression = "rate(1 hour)"
}

resource "aws_cloudwatch_event_target" "family_stage_settings" {
  provider = aws.family
  rule     = aws_cloudwatch_event_rule.family_stage_settings.name
  arn      = aws_lambda_function.family_stage_api_release.arn
  input    = jsonencode({ action = "look" })
}

resource "aws_lambda_permission" "family_stage_settings" {
  provider      = aws.family
  statement_id  = "hourly-look"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_stage_api_release.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_stage_settings.arn
}

resource "aws_cloudwatch_metric_alarm" "family_stage_settings" {
  provider            = aws.family
  alarm_name          = "family-stage-settings-waiting"
  alarm_description   = "Family staging doesn't run the settings Terraform registered last, 3 hours in a row, or the hourly look has stopped. What to do: ejc3/aws README, \"Family API staging releases\"."
  namespace           = "FamilyStageRelease"
  metric_name         = "SettingsWaiting"
  statistic           = "Maximum"
  period              = 3600
  evaluation_periods  = 3
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}
