locals {
  # These are the immutable subject names already used by the staging deploy role.
  repository      = "dolphin-labs"
  workflow_prefix = "dolphin-labs-hq/dolphin-labs/.github/workflows/"
  subject_prefix  = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:"
  main_ref        = "refs/heads/main"
  oidc            = "token.actions.githubusercontent.com"
  prod_workflow   = "family-deploy-api-prod.yml"
  stage_workflow  = "family-deploy-api.yml"
  prod            = "family-prod"
  proof_env       = "family-stage-proof"
  stage_repo      = "arn:aws:ecr:${var.region}:${var.staging_account_id}:repository/family/api"
  prod_repo_name  = "${local.prod}/api"
  prod_repo       = "arn:aws:ecr:${var.region}:${var.account_id}:repository/${local.prod_repo_name}"
  prod_repo_uri   = "${var.account_id}.dkr.ecr.${var.region}.amazonaws.com/${local.prod_repo_name}"
  service         = "arn:aws:ecs:${var.region}:${var.account_id}:service/${local.prod}/${local.prod}"
  definition      = "arn:aws:ecs:${var.region}:${var.account_id}:task-definition/${local.prod}:*"
  rds             = "arn:aws:rds:${var.region}:${var.account_id}"
  task_roles = [
    "arn:aws:iam::${var.account_id}:role/${local.prod}-task",
    "arn:aws:iam::${var.account_id}:role/${local.prod}-task-execution",
  ]
  prod_claims = {
    "${local.oidc}:aud"              = "sts.amazonaws.com"
    "${local.oidc}:sub"              = "${local.subject_prefix}${local.prod}"
    "${local.oidc}:ref"              = local.main_ref
    "${local.oidc}:job_workflow_ref" = "${local.workflow_prefix}${local.prod_workflow}@${local.main_ref}"
  }
  stage_claims = {
    "${local.oidc}:aud"              = "sts.amazonaws.com"
    "${local.oidc}:sub"              = "${local.subject_prefix}${local.proof_env}"
    "${local.oidc}:ref"              = local.main_ref
    "${local.oidc}:job_workflow_ref" = "${local.workflow_prefix}${local.stage_workflow}@${local.main_ref}"
  }
}

# Main's merge queue and CI gate releases. AWS independently checks the branch and exact workflow before issuing credentials. The environment itself is there before
# (family-prod-environments.tf, for main alone), and is given to this module so that nothing here comes earlier.

# Whether production's API is released at all: dolphin-labs' release runs only while this says `on`. Made with the roles, and it says `off`: that releases begin is a
# step of its own, by hand, on the day it's meant. Afterwards its value is left alone, so no apply overrules whoever switches it. If somebody deletes it, it comes back with `off`.
resource "github_actions_variable" "releases" {
  repository    = local.repository
  variable_name = "FAMILY_PROD_API_RELEASES"
  value         = "off"
  depends_on    = [aws_iam_role_policy.deploy]
  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://${local.oidc}"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "deploy" {
  name = "family-prod-api-ci"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = local.prod_claims }
    }]
  })
  depends_on = [terraform_data.environment]
}

resource "aws_iam_role_policy" "deploy" {
  name = "copy-and-request-family-production-release"
  role = aws_iam_role.deploy.id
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
        Resource = local.prod_repo
      },
      { Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.release.arn },
      { Effect = "Allow", Action = "dynamodb:GetItem", Resource = aws_dynamodb_table.stage_tested.arn },
      # The workflow checks that ECS runs the exact revision before and after each outside smoke.
      { Effect = "Allow", Action = "ecs:DescribeServices", Resource = local.service },
      {
        Effect   = "Allow", Action = ["rds:CreateDBSnapshot", "rds:DescribeDBSnapshots"]
        Resource = ["${local.rds}:db:${local.prod}", "${local.rds}:snapshot:${local.prod}-predeploy-*"]
      },
    ]
  })
}

# New read-only role. The existing staging deploy role, service and ECR policy are untouched.
resource "aws_iam_role" "stage_pull" {
  provider = aws.stage
  name     = "family-prod-api-stage-pull"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = var.staging_oidc_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = local.prod_claims }
    }]
  })
  depends_on = [terraform_data.environment]
}

resource "aws_iam_role_policy" "stage_pull" {
  provider = aws.stage
  name     = "read-only-family-staging-image"
  role     = aws_iam_role.stage_pull.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      {
        Effect   = "Allow"
        Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:DescribeImages"]
        Resource = local.stage_repo
      },
    ]
  })
}

# The stage release journal records an ECS submission before the outside smoke.
# Only the staging workflow can record a successful smoke in this separate table.
resource "aws_dynamodb_table" "stage_tested" {
  name                        = "family-prod-api-stage-tested"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "commit"
  deletion_protection_enabled = true
  attribute {
    name = "commit"
    type = "S"
  }
  point_in_time_recovery { enabled = true }
}

# A separate GitHub job after the outside smoke gets this environment. The build
# job's existing family-stage token cannot assume the attestor.
resource "github_repository_environment" "stage_proof" {
  repository  = local.repository
  environment = local.proof_env
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "stage_proof_main" {
  repository     = local.repository
  environment    = github_repository_environment.stage_proof.environment
  branch_pattern = "main"
}

resource "aws_iam_role" "stage_attest" {
  name = "family-prod-api-stage-attest"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = local.stage_claims }
    }]
  })
  depends_on = [github_repository_environment_deployment_policy.stage_proof_main]
}

resource "aws_iam_role_policy" "stage_attest" {
  name = "record-family-staging-smoke-only"
  role = aws_iam_role.stage_attest.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "dynamodb:PutItem"
      Resource = aws_dynamodb_table.stage_tested.arn
      Condition = {
        "ForAllValues:StringEquals"  = { "dynamodb:Attributes" = ["commit", "digest", "stage_run_id"] }
        "ForAllValues:StringNotLike" = { "dynamodb:LeadingKeys" = ["dump/*"] } # the nightly copy's own proofs (modules/family-dump-image)
        StringEqualsIfExists         = { "dynamodb:ReturnValues" = "NONE" }
      }
    }]
  })
}

resource "github_actions_environment_variable" "stage_attestor" {
  for_each = {
    FAMILY_STAGE_ATTEST_ROLE_ARN = aws_iam_role.stage_attest.arn
    FAMILY_STAGE_PROOF_TABLE     = aws_dynamodb_table.stage_tested.name
  }
  repository    = local.repository
  environment   = github_repository_environment.stage_proof.environment
  variable_name = each.key
  value         = each.value
}

resource "github_actions_environment_variable" "production" {
  for_each = {
    FAMILY_PROD_DEPLOY_ROLE_ARN   = aws_iam_role.deploy.arn
    FAMILY_STAGE_PULL_ROLE_ARN    = aws_iam_role.stage_pull.arn
    FAMILY_PROD_RELEASE_LAMBDA    = aws_lambda_function.release.function_name
    FAMILY_PROD_STAGE_PROOF_TABLE = aws_dynamodb_table.stage_tested.name
  }
  repository    = local.repository
  environment   = var.environment
  variable_name = each.key
  value         = each.value
}

resource "aws_dynamodb_table" "journal" {
  name                        = "family-prod-api-release"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "service"
  deletion_protection_enabled = true
  attribute {
    name = "service"
    type = "S"
  }
  point_in_time_recovery { enabled = true }
}

resource "aws_cloudwatch_log_group" "release" {
  name              = "/aws/lambda/family-prod-api-release"
  retention_in_days = 30
}

resource "aws_iam_role" "release" {
  name = "family-prod-api-release"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "release" {
  name = "deploy-only-confirmed-family-images"
  role = aws_iam_role.release.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.release.arn}:*" },
      { Effect = "Allow", Action = "dynamodb:GetItem", Resource = aws_dynamodb_table.stage_tested.arn },
      {
        Effect    = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem"], Resource = aws_dynamodb_table.journal.arn
        Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = [local.prod] } }
      },
      { Effect = "Allow", Action = "ecr:BatchGetImage", Resource = local.prod_repo },
      { Effect = "Allow", Action = "ecs:DescribeServices", Resource = local.service },
      {
        Effect = "Allow", Action = "ecs:UpdateService", Resource = local.service
        Condition = {
          ArnLike              = { "ecs:task-definition" = local.definition }
          StringEqualsIfExists = { "ecs:enable-execute-command" = "false" }
        }
      },
      {
        Effect    = "Allow", Action = "ecs:DescribeTaskDefinition", Resource = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Effect = "Allow", Action = "ecs:RegisterTaskDefinition", Resource = local.definition
        Condition = {
          StringEquals                = { "aws:RequestTag/ReleaseBroker" = "family-prod-api-release" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FamilyCommit", "ReleaseBroker"] }
        }
      },
      {
        Effect = "Allow", Action = "ecs:TagResource", Resource = local.definition
        Condition = {
          StringEquals                = { "ecs:CreateAction" = "RegisterTaskDefinition" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["FamilyCommit", "ReleaseBroker"] }
        }
      },
      {
        Effect    = "Allow", Action = "iam:PassRole", Resource = local.task_roles
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
    ]
  })
}

data "archive_file" "release" {
  type        = "zip"
  output_path = "${path.root}/.terraform/family-prod-api-release.zip"
  source {
    filename = "release.py"
    content  = file("${path.module}/release.py")
  }
}

resource "aws_lambda_function" "release" {
  function_name                  = "family-prod-api-release"
  role                           = aws_iam_role.release.arn
  runtime                        = "python3.13"
  handler                        = "release.handler"
  architectures                  = ["arm64"]
  filename                       = data.archive_file.release.output_path
  source_code_hash               = data.archive_file.release.output_base64sha256
  timeout                        = 50
  reserved_concurrent_executions = 1
  environment {
    variables = {
      JOURNAL         = aws_dynamodb_table.journal.name
      STAGE_TESTED    = aws_dynamodb_table.stage_tested.name
      REPOSITORY_NAME = local.prod_repo_name
      REPOSITORY_URI  = local.prod_repo_uri
      SERVICE_ARN     = local.service
    }
  }
  depends_on = [aws_iam_role_policy.release]
}

# Carries the order: whatever names it waits until the environment is there and closed to everything but main.
resource "terraform_data" "environment" {
  input = var.environment
}
