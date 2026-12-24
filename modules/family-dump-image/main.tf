# The program of production's nightly copy follows the release that is live: README.md, "Family production's nightly copy: its image". image.py says
# how and why. dolphin-labs makes the schedule, its task and both image repositories (apps/family/infra/modules/app/dump.tf). This has only the names.

locals {
  name       = "family-prod-dump"
  function   = "family-prod-dump-image"
  repository = "dolphin-labs"
  oidc       = "token.actions.githubusercontent.com"
  # dolphin-labs' two workflows for the image, each apart from the API's releases, so that none of those waits for it. An environment for each job.
  jobs = {
    family-dump-image = "family-dump-image.yml" # staging: builds, tries and publishes
    family-dump-proof = "family-dump-image.yml" # staging: records that it was tried
    family-prod-dump  = "family-dump-release.yml"
  }
  # GitHub's immutable names, as modules/family-api-release has them: the one workflow, on main, in the job's own environment.
  claims = { for job, workflow in local.jobs : job => {
    "${local.oidc}:aud"              = "sts.amazonaws.com"
    "${local.oidc}:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:${job}"
    "${local.oidc}:ref"              = "refs/heads/main"
    "${local.oidc}:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/${workflow}@refs/heads/main"
  } }
  # An entry of the copy's own in the table of proofs. The API's are the bare commits.
  proof_keys     = "dump/*"
  arn            = "${var.region}:${var.account_id}"
  definition     = "arn:aws:ecs:${local.arn}:task-definition/${local.name}:*"
  cluster        = "arn:aws:ecs:${local.arn}:cluster/family-prod"
  schedule       = "arn:aws:scheduler:${local.arn}:schedule/${local.name}/${local.name}"
  execution_role = "arn:aws:iam::${var.account_id}:role/${local.name}-execution"
  starter_role   = "arn:aws:iam::${var.account_id}:role/${local.name}-schedule"
  prod_image     = "arn:aws:ecr:${local.arn}:repository/family-prod/dump"
  stage_image    = "arn:aws:ecr:${var.region}:${var.staging_account_id}:repository/family/dump"
  publish = [
    "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
    "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage",
  ]
  reads_proofs = {
    Effect    = "Allow"
    Action    = "dynamodb:GetItem"
    Resource  = var.release.proof_table_arn
    Condition = { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = [local.proof_keys] }, Null = { "dynamodb:LeadingKeys" = "false" } }
  }
  writes_own_entry = {
    Effect   = "Allow"
    Action   = "dynamodb:PutItem"
    Resource = var.release.proof_table_arn
    Condition = {
      "ForAllValues:StringEquals" = { "dynamodb:Attributes" = ["commit", "digest", "stage_run_id"] }
      "ForAllValues:StringLike"   = { "dynamodb:LeadingKeys" = [local.proof_keys] }
      Null                        = { "dynamodb:LeadingKeys" = "false" }
      StringEqualsIfExists        = { "dynamodb:ReturnValues" = "NONE" }
    }
  }
}

# ------------------------------------------------------------ staging: build, test, publish, prove
resource "github_repository_environment" "job" {
  for_each    = local.claims
  repository  = local.repository
  environment = each.key
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "main_only" {
  for_each       = local.claims
  repository     = local.repository
  environment    = github_repository_environment.job[each.key].environment
  branch_pattern = "main"
}

resource "aws_iam_role" "push" {
  provider = aws.stage
  name     = "family-stage-dump-ci"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = var.staging_oidc_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = local.claims["family-dump-image"] }
    }]
  })
  depends_on = [github_repository_environment_deployment_policy.main_only]
}

resource "aws_iam_role_policy" "push" {
  provider = aws.stage
  name     = "publish-family-stage-dump-only"
  role     = aws_iam_role.push.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      { Effect = "Allow", Action = local.publish, Resource = local.stage_image },
    ]
  })
}

resource "aws_iam_role" "attest" {
  name = "family-prod-dump-stage-attest"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = var.release.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = local.claims["family-dump-proof"] }
    }]
  })
  depends_on = [github_repository_environment_deployment_policy.main_only]
}

resource "aws_iam_role_policy" "attest" {
  name   = "record-a-proved-dump-image-only"
  role   = aws_iam_role.attest.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [local.writes_own_entry] })
}

resource "github_actions_environment_variable" "job" {
  for_each = {
    FAMILY_DUMP_PUSH_ROLE_ARN   = { environment = "family-dump-image", value = aws_iam_role.push.arn }
    FAMILY_DUMP_ATTEST_ROLE_ARN = { environment = "family-dump-proof", value = aws_iam_role.attest.arn }
    FAMILY_STAGE_PROOF_TABLE    = { environment = "family-dump-proof", value = var.release.proof_table }

    FAMILY_PROD_DUMP_ROLE_ARN       = { environment = "family-prod-dump", value = aws_iam_role.release.arn }
    FAMILY_STAGE_DUMP_PULL_ROLE_ARN = { environment = "family-prod-dump", value = aws_iam_role.stage_pull.arn }
    FAMILY_PROD_DUMP_LAMBDA         = { environment = "family-prod-dump", value = aws_lambda_function.image.function_name }
    FAMILY_PROD_STAGE_PROOF_TABLE   = { environment = "family-prod-dump", value = var.release.proof_table }
  }
  repository    = local.repository
  environment   = github_repository_environment.job[each.value.environment].environment
  variable_name = each.key
  value         = each.value.value
}

# ------------------------------------------------------------ production: copy the image, ask the function
resource "aws_iam_role" "stage_pull" {
  provider = aws.stage
  name     = "family-prod-dump-stage-pull"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = var.staging_oidc_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = local.claims["family-prod-dump"] }
    }]
  })
  depends_on = [github_repository_environment_deployment_policy.main_only]
}

resource "aws_iam_role_policy" "stage_pull" {
  provider = aws.stage
  name     = "read-only-family-staging-dump-image"
  role     = aws_iam_role.stage_pull.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:DescribeImages"], Resource = local.stage_image },
    ]
  })
}

resource "aws_iam_role" "release" {
  name = "family-prod-dump-ci"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = var.release.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = local.claims["family-prod-dump"] }
    }]
  })
  depends_on = [github_repository_environment_deployment_policy.main_only]
}

resource "aws_iam_role_policy" "release" {
  name = "copy-the-dump-image-and-ask-for-it"
  role = aws_iam_role.release.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
      local.reads_proofs,
      { Effect = "Allow", Action = local.publish, Resource = local.prod_image },
      { Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.image.arn },
    ]
  })
}

# ------------------------------------------------------------ the function
resource "aws_dynamodb_table" "journal" {
  name                        = local.function
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "name"
  deletion_protection_enabled = true
  attribute {
    name = "name"
    type = "S"
  }
  point_in_time_recovery { enabled = true }
}

resource "aws_cloudwatch_log_group" "image" {
  name              = "/aws/lambda/${local.function}"
  retention_in_days = 30
}

resource "aws_iam_role" "image" {
  name = local.function
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "image" {
  name = "give-the-nightly-copy-a-checked-image"
  role = aws_iam_role.image.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.image.arn}:*" },
      # both proofs of a commit: the image's own, and the API's, whose staging run says which release is the newer
      { Effect = "Allow", Action = "dynamodb:GetItem", Resource = var.release.proof_table_arn },
      { Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:PutItem"], Resource = aws_dynamodb_table.journal.arn },
      { Effect = "Allow", Action = "ecr:BatchGetImage", Resource = local.prod_image },
      { Effect = "Allow", Action = ["scheduler:GetSchedule", "scheduler:UpdateSchedule"], Resource = local.schedule },
      {
        Effect    = "Allow", Action = "ecs:DescribeTaskDefinition", Resource = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        Effect = "Allow", Action = "ecs:RegisterTaskDefinition", Resource = local.definition
        Condition = {
          StringEquals                = { "aws:RequestTag/ReleaseBroker" = local.function }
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
        Effect = "Allow", Action = "ecs:RunTask", Resource = local.definition
        Condition = {
          ArnEquals            = { "ecs:cluster" = local.cluster }
          StringEqualsIfExists = { "ecs:enable-execute-command" = "false" }
        }
      },
      {
        Effect    = "Allow", Action = "ecs:DescribeTasks", Resource = "arn:aws:ecs:${local.arn}:task/family-prod/*"
        Condition = { ArnEquals = { "ecs:cluster" = local.cluster } }
      },
      {
        Effect    = "Allow", Action = "iam:PassRole", Resource = var.writer_role_arn
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      {
        Effect    = "Allow", Action = "iam:PassRole", Resource = local.execution_role
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      {
        Effect    = "Allow", Action = "iam:PassRole", Resource = local.starter_role
        Condition = { StringEquals = { "iam:PassedToService" = "scheduler.amazonaws.com" } }
      },
    ]
  })
}

data "archive_file" "image" {
  type        = "zip"
  output_path = "${path.root}/.terraform/${local.function}.zip"
  source {
    filename = "image.py"
    content  = file("${path.module}/image.py")
  }
}

resource "aws_lambda_function" "image" {
  function_name                  = local.function
  role                           = aws_iam_role.image.arn
  runtime                        = "python3.13"
  handler                        = "image.handler"
  architectures                  = ["arm64"]
  filename                       = data.archive_file.image.output_path
  source_code_hash               = data.archive_file.image.output_base64sha256
  timeout                        = 50
  reserved_concurrent_executions = 1
  environment {
    variables = {
      ACCOUNT      = var.account_id
      JOURNAL      = aws_dynamodb_table.journal.name
      STAGE_TESTED = var.release.proof_table
    }
  }
  depends_on = [aws_iam_role_policy.image, aws_cloudwatch_log_group.image]
}

# ------------------------------------------------------------ does the schedule still have what it was given?
resource "aws_cloudwatch_event_rule" "look" {
  name                = "${local.function}-look"
  description         = "Whether production's nightly copy still has the program it was given"
  schedule_expression = "rate(12 hours)"
}

resource "aws_cloudwatch_event_target" "look" {
  rule  = aws_cloudwatch_event_rule.look.name
  arn   = aws_lambda_function.image.arn
  input = jsonencode({ action = "look" })
}

resource "aws_lambda_permission" "look" {
  statement_id  = "AllowLook"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.image.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.look.arn
}

resource "aws_cloudwatch_metric_alarm" "strayed" {
  alarm_name          = "family-prod-dump-strayed"
  alarm_description   = "Production's nightly copy has another task than the one it was given after the newest release, or lacks a setting that was changed since, or nothing has looked for a day. Run family-dump-release.yml for the newest release (README.md, \"Family production's nightly copy: its image\"). It also fires when it is first switched on, until the first look."
  namespace           = "Family/Backup"
  metric_name         = "ScheduleStrayed"
  dimensions          = { Schedule = local.name }
  statistic           = "Maximum"
  period              = 86400
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "breaching"
  alarm_actions       = [var.alarm_topic_arn]
}
