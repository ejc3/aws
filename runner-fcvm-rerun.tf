# Automatic 1x spot-reclaim rerun for ejc3/fcvm metal runners (#1277), extending the #488
# app-runner contract to Pattern B (`runner-i-*`) across all configured runner regions
# (`us-east-2` and `us-west-1`).
#
# Kept separate from `runner_lambda` (`runner-autoscale.tf`) so the launch/termination role
# does not widen its DynamoDB or CloudWatch permissions, and separate from `runner_app`
# (`runner-app.tf`) because metal runners span multiple regions and authenticate with
# `/github-runner/pat`.

resource "aws_cloudwatch_log_group" "runner_fcvm_rerun" {
  count             = var.enable_github_runner ? 1 : 0
  name              = "/aws/lambda/github-runner-fcvm-rerun"
  retention_in_days = 30
}

# Abnormal metal-runner exits (#1277 part 2): when `fcvm-runner-job after` powers off a host
# after a non-success runner exit (e.g. listener wedged mid-job), it ships the runner unit's
# last journal lines and /proc/loadavg here before poweroff.
resource "aws_cloudwatch_log_group" "runner_exit" {
  count             = var.enable_github_runner ? 1 : 0
  name              = "/aws/ec2/github-runner-exit"
  retention_in_days = 30
}

data "archive_file" "runner_fcvm_rerun" {
  count            = var.enable_github_runner ? 1 : 0
  type             = "zip"
  output_file_mode = "0664"
  source_file      = "${path.module}/runner-fcvm-rerun/rerun.py"
  output_path      = "${path.module}/.terraform/runner-fcvm-rerun.zip"
}

resource "aws_iam_role" "runner_fcvm_rerun" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-runner-fcvm-rerun"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "runner_fcvm_rerun" {
  count = var.enable_github_runner ? 1 : 0
  name  = "fcvm-metal-spot-rerun"
  role  = aws_iam_role.runner_fcvm_rerun[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.runner_fcvm_rerun[0].arn}:log-stream:*"
      },
      {
        Sid       = "DescribeMetalRunners"
        Effect    = "Allow"
        Action    = "ec2:DescribeInstances"
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.runner_regions } }
      },
      {
        Sid      = "RerunState"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]
        Resource = aws_dynamodb_table.runner_app_reruns[0].arn
      },
      {
        Sid      = "ReadFcvmToken"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/pat"
      },
      {
        Sid       = "SpotMetrics"
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "GitHubRunners" } }
      },
    ]
  })
}

resource "aws_lambda_function" "runner_fcvm_rerun" {
  count                          = var.enable_github_runner ? 1 : 0
  function_name                  = "github-runner-fcvm-rerun"
  description                    = "Rerun an ejc3/fcvm metal-runner job once when EC2 reclaimed its spot host mid-job"
  runtime                        = "python3.12"
  handler                        = "rerun.handler"
  filename                       = data.archive_file.runner_fcvm_rerun[0].output_path
  source_code_hash               = data.archive_file.runner_fcvm_rerun[0].output_base64sha256
  role                           = aws_iam_role.runner_fcvm_rerun[0].arn
  timeout                        = 120
  reserved_concurrent_executions = 1

  environment {
    variables = {
      REPO             = "ejc3/fcvm"
      RUNNER_REGIONS   = jsonencode(local.runner_regions)
      RERUNS_TABLE     = aws_dynamodb_table.runner_app_reruns[0].name
      GITHUB_PAT_PARAM = "/github-runner/pat"
      METRIC_NAMESPACE = "GitHubRunners"
    }
  }

  depends_on = [aws_cloudwatch_log_group.runner_fcvm_rerun, aws_iam_role_policy.runner_fcvm_rerun]
}

resource "aws_cloudwatch_event_rule" "runner_fcvm_rerun" {
  count               = var.enable_github_runner ? 1 : 0
  name                = "github-runner-fcvm-rerun"
  schedule_expression = "rate(2 minutes)"
}

resource "aws_lambda_permission" "runner_fcvm_rerun" {
  count         = var.enable_github_runner ? 1 : 0
  statement_id  = "AllowScheduledRerunScan"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.runner_fcvm_rerun[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.runner_fcvm_rerun[0].arn
}

resource "aws_cloudwatch_event_target" "runner_fcvm_rerun" {
  count      = var.enable_github_runner ? 1 : 0
  rule       = aws_cloudwatch_event_rule.runner_fcvm_rerun[0].name
  arn        = aws_lambda_function.runner_fcvm_rerun[0].arn
  depends_on = [aws_lambda_permission.runner_fcvm_rerun]
}

resource "aws_cloudwatch_metric_alarm" "runner_fcvm_rerun_errors" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-runner-fcvm-rerun-errors"
  alarm_description   = "github-runner-fcvm-rerun is failing; spot-reclaimed ejc3/fcvm metal jobs may not be rerun automatically."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.runner_fcvm_rerun[0].function_name }
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  period              = 300
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  statistic           = "Sum"
  treat_missing_data  = "notBreaching"
}
