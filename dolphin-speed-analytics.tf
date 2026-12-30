# dolphin-speed-analytics.tf
#
# Narrow read-only management-account proxy for dolphin-reconcile's speed check (ejc3/aws#1783, dolphin-labs#13055).
#
# Cloudflare's Account Analytics Read permission group also authorizes account-wide Zero Trust Gateway, WARP, Access
# and Audit Log datasets in this shared Cloudflare account. Keeping the read-only token in the management account and
# exposing only two hardcoded aggregate queries (dolphin-labs-prod Worker quantiles and gamesworthwatching.com RUM FCP)
# over IAM-authenticated cross-account Lambda invocation prevents account-wide analytics credentials or personal/family
# Zero Trust telemetry from entering the Dolphin AWS account.

locals {
  dolphin_speed_analytics_name     = "dolphin-speed-analytics"
  dolphin_speed_analytics_worker   = "dolphin-labs-prod"
  dolphin_speed_analytics_rum_host = "gamesworthwatching.com"
}

data "archive_file" "dolphin_speed_analytics" {
  type        = "zip"
  output_path = "${path.module}/.terraform-dolphin-speed-analytics.zip"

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
    ]
  })
}

resource "aws_lambda_function" "dolphin_speed_analytics" {
  function_name                  = local.dolphin_speed_analytics_name
  description                    = "Read-only Cloudflare GraphQL proxy for dolphin-reconcile speed check (hardcoded Worker quantiles and RUM FCP only)"
  role                           = aws_iam_role.dolphin_speed_analytics.arn
  handler                        = "index.lambda_handler"
  runtime                        = "python3.12"
  architectures                  = ["arm64"]
  timeout                        = 30
  memory_size                    = 256
  reserved_concurrent_executions = 5
  filename                       = data.archive_file.dolphin_speed_analytics.output_path
  source_code_hash               = data.archive_file.dolphin_speed_analytics.output_base64sha256

  environment {
    variables = {
      CLOUDFLARE_ACCOUNT_ID   = var.cloudflare_account_id
      CLOUDFLARE_TOKEN_SECRET = aws_secretsmanager_secret.cloudflare_observability_token.name
      WORKER_NAME             = local.dolphin_speed_analytics_worker
      RUM_HOST                = local.dolphin_speed_analytics_rum_host
    }
  }

  tags = { Name = local.dolphin_speed_analytics_name, Project = "dolphin" }

  depends_on = [
    aws_cloudwatch_log_group.dolphin_speed_analytics,
    aws_iam_role_policy.dolphin_speed_analytics,
    aws_secretsmanager_secret_policy.cloudflare_observability_token,
  ]
}

resource "aws_lambda_permission" "dolphin_speed_analytics_reconcile" {
  count         = local.dolphin_enabled ? 1 : 0
  statement_id  = "AllowDolphinReconcileInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.dolphin_speed_analytics.function_name
  principal     = "arn:aws:iam::${local.dolphin_account_id}:role/dolphin-reconcile"
}

output "dolphin_speed_analytics" {
  description = "Read-only Cloudflare speed analytics proxy Lambda invoked by dolphin-reconcile."
  value = {
    function_name = aws_lambda_function.dolphin_speed_analytics.function_name
    function_arn  = aws_lambda_function.dolphin_speed_analytics.arn
  }
}
