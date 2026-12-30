# dolphin-speed-analytics.tf
#
# One-way management-account exporter for Dolphin's visitor and Worker speed metrics (ejc3/aws#1783, dolphin-labs#13055).
#
# Cloudflare's Account Analytics Read permission group also authorizes account-wide Zero Trust Gateway, WARP, Access
# and Audit Log datasets in this shared Cloudflare account. Rather than placing an account-wide analytics token in the
# Dolphin AWS account or letting Dolphin invoke anything in this account (trust runs strictly one way, management into
# Dolphin), this scheduled Lambda keeps the read-only token here, executes one static aggregate GraphQL query for
# dolphin-labs-prod and gamesworthwatching.com, and pushes only the aggregate metrics into CloudWatch namespace
# Dolphin/Speed in the Dolphin account through a narrow PutMetricData-only role there.

locals {
  dolphin_speed_analytics_name      = "dolphin-speed-analytics"
  dolphin_speed_analytics_worker    = "dolphin-labs-prod"
  dolphin_speed_analytics_rum_host  = "gamesworthwatching.com"
  dolphin_speed_analytics_namespace = "Dolphin/Speed"
}

data "archive_file" "dolphin_speed_analytics" {
  type        = "zip"
  output_path = "${path.module}/.terraform/dolphin-speed-analytics.zip"

  source {
    content  = file("${path.module}/scripts/dolphin-speed-analytics.py")
    filename = "index.py"
  }
}

resource "aws_cloudwatch_log_group" "dolphin_speed_analytics" {
  name              = "/aws/lambda/${local.dolphin_speed_analytics_name}"
  retention_in_days = 14
  tags              = { Name = local.dolphin_speed_analytics_name, Project = "dolphin" }
}

resource "aws_iam_role" "dolphin_speed_analytics" {
  name = "${local.dolphin_speed_analytics_name}-lambda"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = local.dolphin_speed_analytics_name, Project = "dolphin" }
}

# One-way writer role in the Dolphin account: trusts only this management-account Lambda role and may only publish
# metrics into the Dolphin/Speed namespace.
resource "aws_iam_role" "dolphin_speed_metrics_writer" {
  provider             = aws.dolphin
  name                 = "dolphin-speed-metrics-writer"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.dolphin_speed_analytics.arn }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = "dolphin-speed-metrics-writer", Project = "dolphin", Managed = "terraform" }
}

resource "aws_iam_role_policy" "dolphin_speed_metrics_writer" {
  provider = aws.dolphin
  name     = "put-dolphin-speed-metrics"
  role     = aws_iam_role.dolphin_speed_metrics_writer.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "PutDolphinSpeedMetricsOnly"
      Effect    = "Allow"
      Action    = "cloudwatch:PutMetricData"
      Resource  = "*"
      Condition = { StringEquals = { "cloudwatch:namespace" = local.dolphin_speed_analytics_namespace } }
    }]
  })
}

resource "aws_iam_role_policy" "dolphin_speed_analytics" {
  name = "${local.dolphin_speed_analytics_name}-lambda"
  role = aws_iam_role.dolphin_speed_analytics.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteItsOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.dolphin_speed_analytics.arn}:*"
      },
      {
        Sid      = "ReadCloudflareObservabilityTokenOnly"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.cloudflare_observability_token.arn
      },
      {
        Sid      = "AssumeDolphinSpeedMetricsWriter"
        Effect   = "Allow"
        Action   = "sts:AssumeRole"
        Resource = aws_iam_role.dolphin_speed_metrics_writer.arn
      },
    ]
  })
}

resource "aws_lambda_function" "dolphin_speed_analytics" {
  function_name                  = local.dolphin_speed_analytics_name
  description                    = "One-way Cloudflare GraphQL exporter for Dolphin/Speed metrics (dolphin-labs-prod Worker quantiles and gamesworthwatching.com RUM FCP only)"
  role                           = aws_iam_role.dolphin_speed_analytics.arn
  handler                        = "index.lambda_handler"
  runtime                        = "python3.12"
  architectures                  = ["arm64"]
  timeout                        = 60
  memory_size                    = 256
  reserved_concurrent_executions = 1
  filename                       = data.archive_file.dolphin_speed_analytics.output_path
  source_code_hash               = data.archive_file.dolphin_speed_analytics.output_base64sha256

  environment {
    variables = {
      CLOUDFLARE_ACCOUNT_ID   = var.cloudflare_account_id
      CLOUDFLARE_TOKEN_SECRET = aws_secretsmanager_secret.cloudflare_observability_token.name
      WORKER_NAME             = local.dolphin_speed_analytics_worker
      RUM_HOST                = local.dolphin_speed_analytics_rum_host
      METRIC_WRITER_ROLE_ARN  = aws_iam_role.dolphin_speed_metrics_writer.arn
      METRIC_NAMESPACE        = local.dolphin_speed_analytics_namespace
      METRIC_REGION           = var.aws_region
    }
  }

  tags = { Name = local.dolphin_speed_analytics_name, Project = "dolphin" }

  depends_on = [
    aws_cloudwatch_log_group.dolphin_speed_analytics,
    aws_iam_role_policy.dolphin_speed_analytics,
    aws_iam_role_policy.dolphin_speed_metrics_writer,
    aws_secretsmanager_secret_policy.cloudflare_observability_token,
  ]
}

resource "aws_lambda_function_event_invoke_config" "dolphin_speed_analytics" {
  function_name          = aws_lambda_function.dolphin_speed_analytics.function_name
  maximum_retry_attempts = 0
}

resource "aws_cloudwatch_event_rule" "dolphin_speed_analytics" {
  name                = local.dolphin_speed_analytics_name
  description         = "Export gamesworthwatching.com RUM FCP and dolphin-labs-prod Worker quantiles to Dolphin/Speed hourly"
  schedule_expression = "rate(1 hour)"
  tags                = { Name = local.dolphin_speed_analytics_name, Project = "dolphin" }
}

resource "aws_cloudwatch_event_target" "dolphin_speed_analytics" {
  rule = aws_cloudwatch_event_rule.dolphin_speed_analytics.name
  arn  = aws_lambda_function.dolphin_speed_analytics.arn
}

resource "aws_lambda_permission" "dolphin_speed_analytics_events" {
  statement_id  = "AllowHourlySchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.dolphin_speed_analytics.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.dolphin_speed_analytics.arn
}

output "dolphin_speed_analytics" {
  description = "One-way Cloudflare speed analytics exporter Lambda publishing to Dolphin/Speed."
  value = {
    function_name    = aws_lambda_function.dolphin_speed_analytics.function_name
    metric_namespace = local.dolphin_speed_analytics_namespace
  }
}
