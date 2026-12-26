# Warm small Linux spot runner pool for dolphin-labs' seconds-long CI jobs (#1292).
#
# Off since December 2026: no job ever asked for its label (#1292). Set warm_tiny_hosts to 2 to bring it back.
#
# Keeps var.warm_tiny_hosts (default 0) diversified xlarge spot hosts across local.runner_app_regions
# (us-east-2 primary, us-west-1 fallback), spread across AZs, each running 2 persistent listeners
# registered exclusively to dolphin-labs-hq/dolphin-labs with labels
# [self-hosted, Linux, X64, dolphin, tiny].
#
# Isolated from runner-app.tf's ephemeral 1-job-per-VM pool via Role=github-warm-tiny-runner so
# neither controller can adopt or reap the other's hosts. Set warm_tiny_hosts = 0 to drain and
# shut down cleanly.

variable "warm_tiny_hosts" {
  description = "Number of warm xlarge spot hosts for dolphin-labs seconds-long jobs (0 to disable and drain)"
  type        = number
  default     = 0
}

locals {
  # Cheapest diversified 4-vCPU / 8-GB x86 spot families (us-east-2 primary, us-west-1 fallback).
  runner_warm_tiny_types = ["c6a.xlarge", "c6i.xlarge", "c7i.xlarge", "c7a.xlarge"]
}

resource "aws_cloudwatch_log_group" "runner_warm_tiny" {
  count             = var.enable_github_runner ? 1 : 0
  name              = "/aws/lambda/github-runner-warm-tiny"
  retention_in_days = 30
}

data "archive_file" "runner_warm_tiny" {
  count            = var.enable_github_runner ? 1 : 0
  type             = "zip"
  output_file_mode = "0664"
  source_dir       = "${path.module}/runner-warm-tiny"
  output_path      = "${path.module}/.terraform/runner-warm-tiny.zip"
}

resource "aws_iam_role" "runner_warm_tiny" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-runner-warm-tiny"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "runner_warm_tiny" {
  count = var.enable_github_runner ? 1 : 0
  name  = "github-runner-warm-tiny"
  role  = aws_iam_role.runner_warm_tiny[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.runner_warm_tiny[0].arn}:log-stream:*"
      },
      {
        Sid      = "ReadRunnersAppSecret"
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.github_app_runners[0].arn
      },
      {
        Sid      = "ResolveUbuntuImage"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = [for r in local.runner_app_regions : "arn:aws:ssm:${r}::parameter/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"]
      },
      {
        Sid       = "DescribeInstances"
        Effect    = "Allow"
        Action    = ["ec2:DescribeInstances", "ec2:DescribeImages"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.runner_app_regions } }
      },
      {
        Sid      = "LaunchCanonicalImagesOnly"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}::image/*"]
        Condition = {
          StringEquals = { "ec2:Owner" = [local.runner_app_ami_owner, "amazon"] }
        }
      },
      {
        Sid      = "LaunchPrebuiltRunnerImages"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}::image/*"]
        Condition = {
          StringEquals = {
            "ec2:Owner"               = data.aws_caller_identity.current.account_id
            "aws:ResourceTag/Purpose" = local.runner_app_image_purpose
          }
        }
      },
      {
        Sid      = "LaunchIntoRunnerSubnetsWithAppGroup"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = concat(local.runner_app_subnet_arns, local.runner_app_sg_arns)
      },
      {
        Sid      = "LaunchTaggedWarmTinyInstance"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-warm-tiny-runner", "ec2:MetadataHttpTokens" = "required" }
          ArnEquals    = { "ec2:InstanceProfile" = aws_iam_instance_profile.runner_app[0].arn }
        }
      },
      {
        Sid      = "LaunchTaggedWarmTinyENI"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:network-interface/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-warm-tiny-runner" }
          ArnEquals    = { "ec2:Subnet" = local.runner_app_subnet_arns }
        }
      },
      {
        Sid      = "LaunchWarmTinySpotRequest"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:spot-instances-request/*"]
      },
      {
        Sid      = "LaunchEncryptedWarmTinyVolume"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:volume/*"]
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-warm-tiny-runner" }
          Bool         = { "ec2:Encrypted" = "true" }
        }
      },
      {
        Sid      = "TagOnlyDuringWarmTinyLaunch"
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = flatten([for r in local.runner_app_regions : [for kind in ["instance", "volume", "network-interface"] : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:${kind}/*"]])
        Condition = {
          StringEquals                = { "ec2:CreateAction" = "RunInstances", "aws:RequestTag/Role" = "github-warm-tiny-runner" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["Name", "Role", "Repo", "Size", "Vcpus", "InspectorEc2Exclusion"] }
        }
      },
      {
        Sid      = "DenyTagChangesOutsideLaunch"
        Effect   = "Deny"
        Action   = ["ec2:CreateTags", "ec2:DeleteTags"]
        Resource = "*"
        Condition = {
          StringNotEqualsIfExists = { "ec2:CreateAction" = "RunInstances" }
        }
      },
      {
        Sid      = "TerminateWarmTinyRunnersOnly"
        Effect   = "Allow"
        Action   = "ec2:TerminateInstances"
        Resource = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/*"]
        Condition = {
          StringEquals = { "aws:ResourceTag/Role" = "github-warm-tiny-runner" }
        }
      },
      {
        Sid      = "PassRunnerRoleToEC2Only"
        Effect   = "Allow"
        Action   = "iam:PassRole"
        Resource = aws_iam_role.runner_app_instance[0].arn
        Condition = {
          StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" }
        }
      },
      {
        Sid         = "DenyPassingOtherRoles"
        Effect      = "Deny"
        Action      = "iam:PassRole"
        NotResource = aws_iam_role.runner_app_instance[0].arn
      },
      {
        Sid      = "BrokerWarmTinyBootstrap"
        Effect   = "Allow"
        Action   = ["ssm:PutParameter", "ssm:AddTagsToResource"]
        Resource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/bootstrap/*"
        Condition = {
          StringEquals = { "aws:RequestTag/Role" = "github-warm-tiny-runner" }
          StringLike   = { "aws:RequestTag/InstanceArn" = [for r in local.runner_app_regions : "arn:aws:ec2:${r}:${data.aws_caller_identity.current.account_id}:instance/i-*"] }
        }
      },
      {
        Sid      = "DeleteWarmTinyBootstrap"
        Effect   = "Allow"
        Action   = "ssm:DeleteParameter"
        Resource = "arn:aws:ssm:us-west-1:${data.aws_caller_identity.current.account_id}:parameter/github-runner/bootstrap/*"
        Condition = {
          StringEquals = { "aws:ResourceTag/Role" = "github-warm-tiny-runner" }
        }
      },
      {
        Sid       = "WarmTinyMetrics"
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "GitHubAppRunner" } }
      },
    ]
  })
}

resource "aws_lambda_function" "runner_warm_tiny" {
  count                          = var.enable_github_runner ? 1 : 0
  function_name                  = "github-runner-warm-tiny"
  description                    = "Maintain warm xlarge spot pool for dolphin-labs seconds-long jobs"
  runtime                        = "python3.12"
  handler                        = "reconcile.handler"
  filename                       = data.archive_file.runner_warm_tiny[0].output_path
  source_code_hash               = data.archive_file.runner_warm_tiny[0].output_base64sha256
  role                           = aws_iam_role.runner_warm_tiny[0].arn
  timeout                        = 60
  memory_size                    = 256
  reserved_concurrent_executions = 1

  environment {
    variables = {
      REPO              = "dolphin-labs-hq/dolphin-labs"
      LABELS            = "dolphin,tiny"
      TARGET_HOSTS      = tostring(var.warm_tiny_hosts)
      SLOTS             = "2"
      IMAGE_NAME        = "dolphin-labs-runner"
      RUNNER_APP_SECRET = aws_secretsmanager_secret.github_app_runners[0].name
      INSTANCE_PROFILE  = aws_iam_instance_profile.runner_app[0].name
      LAUNCH_NETWORKS   = jsonencode(local.runner_app_launch_networks)
      INSTANCE_TYPES    = jsonencode(local.runner_warm_tiny_types)
    }
  }

  depends_on = [aws_cloudwatch_log_group.runner_warm_tiny, aws_iam_role_policy.runner_warm_tiny]
}

resource "aws_cloudwatch_event_rule" "runner_warm_tiny" {
  count               = var.enable_github_runner ? 1 : 0
  name                = "github-runner-warm-tiny"
  schedule_expression = "rate(2 minutes)"
}

resource "aws_lambda_permission" "runner_warm_tiny" {
  count         = var.enable_github_runner ? 1 : 0
  statement_id  = "AllowScheduledWarmTinyReconcile"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.runner_warm_tiny[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.runner_warm_tiny[0].arn
}

resource "aws_cloudwatch_event_target" "runner_warm_tiny" {
  count      = var.enable_github_runner ? 1 : 0
  rule       = aws_cloudwatch_event_rule.runner_warm_tiny[0].name
  arn        = aws_lambda_function.runner_warm_tiny[0].arn
  depends_on = [aws_lambda_permission.runner_warm_tiny]
}

resource "aws_cloudwatch_metric_alarm" "runner_warm_tiny_errors" {
  count               = var.enable_github_runner ? 1 : 0
  alarm_name          = "github-runner-warm-tiny-errors"
  alarm_description   = "github-runner-warm-tiny is failing; the warm tiny runner pool may not replace reclaimed or aging hosts."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.runner_warm_tiny[0].function_name }
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  period              = 300
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  statistic           = "Sum"
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "runner_warm_tiny_zero_slots" {
  count               = var.enable_github_runner && var.warm_tiny_hosts > 0 ? 1 : 0
  alarm_name          = "github-runner-warm-tiny-zero-slots"
  alarm_description   = "No warm tiny runner slots are online for dolphin-labs-hq/dolphin-labs for 10 minutes; [self-hosted, dolphin, tiny] jobs will queue."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  namespace           = "GitHubAppRunner"
  metric_name         = "WarmTinyOnlineSlots"
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  statistic           = "Maximum"
  treat_missing_data  = "breaching"
}
