# run-cloud-broker.tf -- leases on run.cloud simulators for CI, without handing CI the run.cloud key.
#
# WHY (owner, 2026-12-02: "create a server for the runner via lambda that starts run.cloud. let it specify a lease.
# give a cancel to api. and renew ... auth that so at least we have some controls"): dolphin-labs' CI runs iPhone UI
# smoke tests on run.cloud's simulators (dolphin-labs#3455). Issue #1195 asked for the run.cloud key as a repository
# secret, which every branch's workflow could read and which spends the shared prepaid balance with no limit. This
# broker is the alternative: CI never holds the key.
#
# HOW: scripts/run-cloud-broker.py behind a Lambda function URL.
#   1. A job asks for a LEASE: POST /v1/leases {"minutes": N} with a GitHub Actions OIDC token (audience
#      run-cloud-broker). The function checks the token's signature against GitHub's keys, its issuer, audience and
#      expiry, that its repository is in var.run_cloud_broker_repositories with the same repository and owner ids (a
#      deleted and re-created repository of that name is refused), and that it is not a pull_request_target run (the
#      base repository's token on a fork's event). Pull requests from forks get no OIDC token. It answers with a lease
#      id and a lease token.
#   2. The job runs the runcloud CLI (or @run-cloud/sdk) with RUN_CLOUD_API_URL = this URL and RUN_CLOUD_API_KEY = the
#      lease token. The broker forwards only what one simulator session needs, adding the real key: create (one session
#      per lease, only the SDK's session fields, its timeouts capped to the lease, tagged lease=<id>, never keep=true),
#      that session's own calls (never its tags; never PUT or PATCH), a list showing only that session, and the asset
#      upload calls an install makes. Paths are checked segment by segment and rebuilt, never passed through.
#      Everything else is refused.
#   3. GET/DELETE /v1/leases/{id} and POST /v1/leases/{id}/renew read, cancel or extend it. Every minute the same
#      function sweeps: the session of every lease past its expiry is deleted and the lease ended.
# CONTROLS: a lease is at most var.run_cloud_broker_max_lease_minutes at a time and
# var.run_cloud_broker_max_total_minutes in all (below run-cloud-reaper's age cap, so the reaper never fights it, and
# stays the backstop); at most var.run_cloud_broker_max_active_per_repo and var.run_cloud_broker_max_active leases at
# once; at most var.run_cloud_broker_daily_minutes leased per UTC day ($0.02 a simulator-minute: 600 is $12 a day).
# Each request is one JSON log line (lease, repo, run, actor, route, status); no token or key is ever logged. A lease and
# the counters it moves change in one DynamoDB transaction; unused minutes go back to the day when a lease ends early.
# At most 10 copies of the function run at once (reserved concurrency), so a flood of calls cannot run up the account.
#
# STATE: the DynamoDB table run-cloud-broker (leases, open-lease counters, the day's minutes), leases kept a week.
# The role reads the one secret (whose resource policy, dev-ai-services.tf, names it), its table and its own logs:
# nothing else in AWS. Its power is the run.cloud key, held only inside the function.
#
# GitHub: dolphin-labs-hq/dolphin-labs gets the repository variable RUN_CLOUD_BROKER_URL; its workflows request
# `id-token: write`, mint a token for audience run-cloud-broker and call the API (see AGENTS.md, "run.cloud broker").

variable "run_cloud_broker_repositories" {
  description = "Repositories whose GitHub Actions OIDC tokens may open run.cloud leases: owner/name to its GitHub repository and owner ids (the token's repository_id and repository_owner_id claims)."
  type = map(object({
    repository_id = string
    owner_id      = string
  }))
  default = {
    "dolphin-labs-hq/dolphin-labs" = { repository_id = "1330391842", owner_id = "316189183" }
  }
}

variable "run_cloud_broker_max_lease_minutes" {
  description = "run.cloud broker: the longest a lease (or one renewal) asks for at once."
  type        = number
  default     = 30

  validation {
    condition     = var.run_cloud_broker_max_lease_minutes == floor(var.run_cloud_broker_max_lease_minutes) && var.run_cloud_broker_max_lease_minutes >= 1 && var.run_cloud_broker_max_lease_minutes <= 60
    error_message = "A whole number from 1 to 60: the function reads it with int()."
  }
}

variable "run_cloud_broker_max_total_minutes" {
  description = "run.cloud broker: the longest a lease lives with every renewal; under the reaper's age cap."
  type        = number
  default     = 55

  validation {
    condition     = var.run_cloud_broker_max_total_minutes == floor(var.run_cloud_broker_max_total_minutes) && var.run_cloud_broker_max_total_minutes >= 1 && var.run_cloud_broker_max_total_minutes <= 240
    error_message = "A whole number from 1 to 240: the function reads it with int()."
  }
}

variable "run_cloud_broker_max_active_per_repo" {
  description = "run.cloud broker: leases one repository may hold open at once."
  type        = number
  default     = 3

  validation {
    condition     = var.run_cloud_broker_max_active_per_repo == floor(var.run_cloud_broker_max_active_per_repo) && var.run_cloud_broker_max_active_per_repo >= 1 && var.run_cloud_broker_max_active_per_repo <= 50
    error_message = "A whole number from 1 to 50: the function reads it with int()."
  }
}

variable "run_cloud_broker_max_active" {
  description = "run.cloud broker: leases open at once across every repository."
  type        = number
  default     = 6

  validation {
    condition     = var.run_cloud_broker_max_active == floor(var.run_cloud_broker_max_active) && var.run_cloud_broker_max_active >= 1 && var.run_cloud_broker_max_active <= 100
    error_message = "A whole number from 1 to 100: the function reads it with int()."
  }
}

variable "run_cloud_broker_daily_minutes" {
  description = "run.cloud broker: lease minutes granted per UTC day across every repository ($0.02 a simulator-minute)."
  type        = number
  default     = 600

  validation {
    condition     = var.run_cloud_broker_daily_minutes == floor(var.run_cloud_broker_daily_minutes) && var.run_cloud_broker_daily_minutes >= 1 && var.run_cloud_broker_daily_minutes <= 10000
    error_message = "A whole number from 1 to 10000: the function reads it with int()."
  }
}

locals {
  run_cloud_broker_name     = "run-cloud-broker"
  run_cloud_broker_audience = "run-cloud-broker"
}

data "archive_file" "run_cloud_broker" {
  type        = "zip"
  output_path = "${path.module}/.terraform/run-cloud-broker.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/run-cloud-broker.py")
  }
}

resource "aws_dynamodb_table" "run_cloud_broker" {
  name         = local.run_cloud_broker_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "ttl"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }

  tags = { Name = local.run_cloud_broker_name }
}

resource "aws_iam_role" "run_cloud_broker" {
  name = local.run_cloud_broker_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "run_cloud_broker" {
  name = local.run_cloud_broker_name
  role = aws_iam_role.run_cloud_broker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadTheRunCloudKey"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.run_cloud_api_key.arn
      },
      {
        Sid      = "ItsLeases"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Scan"]
        Resource = aws_dynamodb_table.run_cloud_broker.arn
      },
      {
        Sid      = "WriteItsOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.run_cloud_broker.arn}:*"
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "run_cloud_broker" {
  name              = "/aws/lambda/${local.run_cloud_broker_name}"
  retention_in_days = 90
}

resource "aws_lambda_function" "run_cloud_broker" {
  function_name = local.run_cloud_broker_name
  role          = aws_iam_role.run_cloud_broker.arn
  handler       = "index.lambda_handler"
  runtime       = "python3.12"
  timeout       = 300 # a create that installs the app waits on run.cloud
  memory_size   = 256
  # Every caller is CI, a few at a time; the cap keeps a flood of unauthenticated calls from using the account's
  # concurrency (and the bill) and leaves room for the minute's sweep.
  reserved_concurrent_executions = 10
  filename                       = data.archive_file.run_cloud_broker.output_path
  source_code_hash               = data.archive_file.run_cloud_broker.output_base64sha256

  environment {
    variables = {
      SECRET_ID            = aws_secretsmanager_secret.run_cloud_api_key.name
      API_URL              = "https://api.run.cloud"
      TABLE                = aws_dynamodb_table.run_cloud_broker.name
      AUDIENCE             = local.run_cloud_broker_audience
      ALLOWED_REPOSITORIES = join(",", [for name, r in var.run_cloud_broker_repositories : "${name}:${r.repository_id}:${r.owner_id}"])
      MAX_LEASE_MINUTES    = tostring(var.run_cloud_broker_max_lease_minutes)
      MAX_TOTAL_MINUTES    = tostring(var.run_cloud_broker_max_total_minutes)
      MAX_ACTIVE_PER_REPO  = tostring(var.run_cloud_broker_max_active_per_repo)
      MAX_ACTIVE           = tostring(var.run_cloud_broker_max_active)
      DAILY_MINUTES        = tostring(var.run_cloud_broker_daily_minutes)
    }
  }

  tags = { Name = local.run_cloud_broker_name }

  depends_on = [
    aws_cloudwatch_log_group.run_cloud_broker,
    aws_iam_role_policy.run_cloud_broker,
    aws_secretsmanager_secret_policy.run_cloud_api_key,
  ]

  lifecycle {
    precondition {
      condition     = var.run_cloud_broker_max_lease_minutes <= var.run_cloud_broker_max_total_minutes
      error_message = "One lease asks for at most its whole lifetime: max_lease_minutes must not exceed max_total_minutes."
    }
    precondition {
      condition     = var.run_cloud_broker_max_total_minutes < var.run_cloud_reaper_max_age_minutes
      error_message = "A lease must end before run-cloud-reaper's age cap, or the reaper deletes a session its lease still holds."
    }
  }
}

# Public on purpose: the function does its own authentication (a GitHub OIDC token to open a lease, then the lease
# token), and every route without one is refused before anything else runs.
resource "aws_lambda_function_url" "run_cloud_broker" {
  function_name      = aws_lambda_function.run_cloud_broker.function_name
  authorization_type = "NONE"
}

# A NONE-auth URL still needs a resource policy: lambda:InvokeFunctionUrl for everyone, and (for URLs made since
# October 2025) lambda:InvokeFunction for everyone only when the call arrives through the function URL.
resource "aws_lambda_permission" "run_cloud_broker_url" {
  statement_id           = "FunctionURLAllowPublicAccess"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.run_cloud_broker.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "run_cloud_broker_url_invoke" {
  statement_id             = "FunctionURLInvokeAllowPublicAccess"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.run_cloud_broker.function_name
  principal                = "*"
  invoked_via_function_url = true
}

resource "aws_cloudwatch_event_rule" "run_cloud_broker_sweep" {
  name                = "run-cloud-broker-sweep"
  description         = "End expired run.cloud leases and delete their sessions"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "run_cloud_broker_sweep" {
  rule  = aws_cloudwatch_event_rule.run_cloud_broker_sweep.name
  arn   = aws_lambda_function.run_cloud_broker.arn
  input = jsonencode({ sweep = true })
}

resource "aws_lambda_permission" "run_cloud_broker_sweep" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.run_cloud_broker.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.run_cloud_broker_sweep.arn
}

resource "aws_lambda_function_event_invoke_config" "run_cloud_broker" {
  function_name          = aws_lambda_function.run_cloud_broker.function_name
  maximum_retry_attempts = 0
}

resource "aws_cloudwatch_metric_alarm" "run_cloud_broker_errors" {
  alarm_name          = "run-cloud-broker-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 900
  statistic           = "Sum"
  threshold           = 3
  alarm_description   = "The run-cloud-broker Lambda failed 3 times in 15 minutes: expired leases may not be swept (run-cloud-reaper is the backstop). Its log names the lease and the call."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  treat_missing_data  = "notBreaching"
  dimensions          = { FunctionName = aws_lambda_function.run_cloud_broker.function_name }
}

# Counts sweeps that FINISHED (the function's sweep-summary log line), not deliveries or invocations: neither HTTP
# calls nor a schedule that fires into a throttled or failing function can hide a stopped sweep.
resource "aws_cloudwatch_log_metric_filter" "run_cloud_broker_sweeps" {
  name           = "run-cloud-broker-sweeps"
  log_group_name = aws_cloudwatch_log_group.run_cloud_broker.name
  pattern        = "{ $.event = \"sweep-summary\" }"

  metric_transformation {
    name          = "SweepsCompleted"
    namespace     = "RunCloudBroker"
    value         = "1"
    default_value = "0"
  }
}

resource "aws_cloudwatch_metric_alarm" "run_cloud_broker_not_running" {
  alarm_name          = "run-cloud-broker-not-sweeping"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 1
  metric_name         = aws_cloudwatch_log_metric_filter.run_cloud_broker_sweeps.metric_transformation[0].name
  namespace           = aws_cloudwatch_log_metric_filter.run_cloud_broker_sweeps.metric_transformation[0].namespace
  period              = 900
  statistic           = "Sum"
  threshold           = 5
  alarm_description   = "Fewer than 5 run-cloud-broker sweeps finished in 15 minutes (one runs every minute): expired leases are not being ended. Its log says why; run-cloud-reaper is the backstop."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  treat_missing_data  = "breaching"
}

# Where dolphin-labs' workflows find the broker (not a secret: the URL is useless without a GitHub OIDC token).
resource "github_actions_variable" "run_cloud_broker_url" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  variable_name = "RUN_CLOUD_BROKER_URL"
  value         = trimsuffix(aws_lambda_function_url.run_cloud_broker.function_url, "/")
}

output "run_cloud_broker" {
  description = "The run.cloud broker: its URL and the audience a GitHub OIDC token must carry."
  value = {
    url      = trimsuffix(aws_lambda_function_url.run_cloud_broker.function_url, "/")
    audience = local.run_cloud_broker_audience
  }
}
