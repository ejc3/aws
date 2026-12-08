# sandbox-bench.tf -- least-privilege AWS plumbing for ejc3/sandbox-bench weekly runs.
#
# Provides:
#   - One Secrets Manager JSON secret (`sandbox-bench/providers`, us-west-1) for
#     benchmark-scoped sandbox API keys (InstaBox, Vercel, plus optional E2B, Daytona,
#     Modal, Fly, Blaxel, Koyeb, etc.) readable only by admins and sandbox-bench-runner.
#   - One GitHub OIDC IAM role (`sandbox-bench-runner`) scoped strictly to
#     `repo:ejc3@1694850/sandbox-bench@1488163181:ref:refs/heads/main`.
#   - One AWS Lambda MicroVM probe (`sandbox-bench-probe` in us-east-2, 3008 MB) with
#     zero AWS API permissions beyond writing its own log group.
#   - Scoped EC2 Spot launch/SSM/terminate permissions for Project=sandbox-bench
#     c7i/c6a/c6i/c7a.large instances across us-east-2 and us-west-1, reusing the
#     existing zero-inbound app-runner security groups and runner subnets (zero idle cost).
#   - A 30-minute reaper Lambda (`sandbox-bench-reaper`) that terminates any
#     Project=sandbox-bench instance older than 45 minutes.

locals {
  sandbox_bench_enabled = var.enable_github_runner
  sandbox_bench_account = data.aws_caller_identity.current.account_id
  sandbox_bench_regions = ["us-east-2", "us-west-1"]
  # The only tag keys a benchmark launch may set (ejc3/sandbox-bench src/providers/aws_ec2_spot.py).
  sandbox_bench_tag_keys = ["Name", "Project", "Purpose"]
}

resource "aws_secretsmanager_secret" "sandbox_bench_providers" {
  count       = local.sandbox_bench_enabled ? 1 : 0
  name        = "sandbox-bench/providers"
  description = "JSON map of benchmark-scoped sandbox provider credentials and non-secret AWS IDs for ejc3/sandbox-bench."
  tags        = { Name = "sandbox-bench/providers", Project = "sandbox-bench" }
}

resource "aws_secretsmanager_secret_policy" "sandbox_bench_providers" {
  count      = local.sandbox_bench_enabled ? 1 : 0
  secret_arn = aws_secretsmanager_secret.sandbox_bench_providers[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdminsAndSandboxBenchRunner"
      Effect    = "Deny"
      Principal = "*"
      # The value only, as every other secret here: denying GetResourcePolicy and DescribeSecret to everyone also
      # blinds IAM Access Analyzer, which then reports the secret as an ACCESS_DENIED finding.
      Action   = "secretsmanager:GetSecretValue"
      Resource = aws_secretsmanager_secret.sandbox_bench_providers[0].arn
      Condition = {
        ArnNotLike = {
          "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.sandbox_bench_runner[0].arn])
        }
      }
    }]
  })
}

# Minimal SSM-only instance role for ephemeral Project=sandbox-bench Spot EC2 boxes.
resource "aws_iam_role" "sandbox_bench_instance" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-instance"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = "sandbox-bench-instance", Project = "sandbox-bench" }
}

resource "aws_iam_role_policy_attachment" "sandbox_bench_instance_ssm" {
  count      = local.sandbox_bench_enabled ? 1 : 0
  role       = aws_iam_role.sandbox_bench_instance[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "sandbox_bench_instance" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-instance"
  role  = aws_iam_role.sandbox_bench_instance[0].name
  tags  = { Name = "sandbox-bench-instance", Project = "sandbox-bench" }
}

# AWS Lambda MicroVM probe in us-east-2 (3008 MB ~= 1.76 vCPU, zero AWS permissions).
data "archive_file" "sandbox_bench_probe" {
  type             = "zip"
  source_file      = "${path.module}/sandbox-bench/probe.py"
  output_path      = "${path.module}/.terraform/sandbox-bench-probe.zip"
  output_file_mode = "0664"
}

resource "aws_iam_role" "sandbox_bench_probe" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-probe"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = "sandbox-bench-probe", Project = "sandbox-bench" }
}

# The probe runs whatever command the workflow sends it, so its role writes its own log group and nothing else
# (AWSLambdaBasicExecutionRole would let it write to every log group, alarmed ones included).
resource "aws_iam_role_policy" "sandbox_bench_probe_logs" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-probe-own-logs"
  role  = aws_iam_role.sandbox_bench_probe[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "OwnLogGroupOnly"
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.sandbox_bench_probe[0].arn}:log-stream:*"
    }]
  })
}

resource "aws_cloudwatch_log_group" "sandbox_bench_probe" {
  provider          = aws.ohio
  count             = local.sandbox_bench_enabled ? 1 : 0
  name              = "/aws/lambda/sandbox-bench-probe"
  retention_in_days = 14
  tags              = { Name = "sandbox-bench-probe", Project = "sandbox-bench" }
}

resource "aws_lambda_function" "sandbox_bench_probe" {
  provider         = aws.ohio
  count            = local.sandbox_bench_enabled ? 1 : 0
  function_name    = "sandbox-bench-probe"
  role             = aws_iam_role.sandbox_bench_probe[0].arn
  handler          = "probe.lambda_handler"
  runtime          = "python3.12"
  memory_size      = 3008
  timeout          = 120
  filename         = data.archive_file.sandbox_bench_probe.output_path
  source_code_hash = data.archive_file.sandbox_bench_probe.output_base64sha256

  environment {
    variables = {
      BENCH_NONCE = "init"
    }
  }

  # BENCH_NONCE is bumped untimed between rounds to measure genuine Lambda cold starts.
  lifecycle {
    ignore_changes = [environment]
  }

  depends_on = [aws_cloudwatch_log_group.sandbox_bench_probe, aws_iam_role_policy.sandbox_bench_probe_logs]
  tags       = { Name = "sandbox-bench-probe", Project = "sandbox-bench" }
}

# Stale Spot EC2 reaper (checks us-east-2 and us-west-1 every 30 min).
data "archive_file" "sandbox_bench_reaper" {
  type             = "zip"
  source_file      = "${path.module}/sandbox-bench/reaper.py"
  output_path      = "${path.module}/.terraform/sandbox-bench-reaper.zip"
  output_file_mode = "0664"
}

resource "aws_iam_role" "sandbox_bench_reaper" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-reaper"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = "sandbox-bench-reaper", Project = "sandbox-bench" }
}

resource "aws_iam_role_policy" "sandbox_bench_reaper_logs" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-reaper-own-logs"
  role  = aws_iam_role.sandbox_bench_reaper[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "OwnLogGroupOnly"
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.sandbox_bench_reaper[0].arn}:log-stream:*"
    }]
  })
}

resource "aws_iam_role_policy" "sandbox_bench_reaper" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-reaper-ec2"
  role  = aws_iam_role.sandbox_bench_reaper[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "DescribeInstances"
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances"]
        Resource = "*"
      },
      {
        Sid      = "TerminateOnlySandboxBenchInstances"
        Effect   = "Allow"
        Action   = ["ec2:TerminateInstances"]
        Resource = [for r in local.sandbox_bench_regions : "arn:aws:ec2:${r}:${local.sandbox_bench_account}:instance/*"]
        Condition = {
          StringEquals = { "ec2:ResourceTag/Project" = "sandbox-bench" }
        }
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "sandbox_bench_reaper" {
  count             = local.sandbox_bench_enabled ? 1 : 0
  name              = "/aws/lambda/sandbox-bench-reaper"
  retention_in_days = 14
  tags              = { Name = "sandbox-bench-reaper", Project = "sandbox-bench" }
}

resource "aws_lambda_function" "sandbox_bench_reaper" {
  count            = local.sandbox_bench_enabled ? 1 : 0
  function_name    = "sandbox-bench-reaper"
  role             = aws_iam_role.sandbox_bench_reaper[0].arn
  handler          = "reaper.lambda_handler"
  runtime          = "python3.12"
  memory_size      = 128
  timeout          = 30
  filename         = data.archive_file.sandbox_bench_reaper.output_path
  source_code_hash = data.archive_file.sandbox_bench_reaper.output_base64sha256

  environment {
    variables = {
      REGIONS         = join(",", local.sandbox_bench_regions)
      MAX_AGE_MINUTES = "45"
    }
  }

  depends_on = [aws_cloudwatch_log_group.sandbox_bench_reaper, aws_iam_role_policy.sandbox_bench_reaper_logs]
  tags       = { Name = "sandbox-bench-reaper", Project = "sandbox-bench" }
}

resource "aws_cloudwatch_event_rule" "sandbox_bench_reaper" {
  count               = local.sandbox_bench_enabled ? 1 : 0
  name                = "sandbox-bench-reaper"
  description         = "Terminate stale Project=sandbox-bench Spot instances every 30 minutes"
  schedule_expression = "rate(30 minutes)"
  tags                = { Name = "sandbox-bench-reaper", Project = "sandbox-bench" }
}

resource "aws_cloudwatch_event_target" "sandbox_bench_reaper" {
  count = local.sandbox_bench_enabled ? 1 : 0
  rule  = aws_cloudwatch_event_rule.sandbox_bench_reaper[0].name
  arn   = aws_lambda_function.sandbox_bench_reaper[0].arn
}

resource "aws_lambda_permission" "sandbox_bench_reaper" {
  count         = local.sandbox_bench_enabled ? 1 : 0
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.sandbox_bench_reaper[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.sandbox_bench_reaper[0].arn
}

# GitHub Actions OIDC role for ejc3/sandbox-bench (main branch only).
resource "aws_iam_role" "sandbox_bench_runner" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-runner"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub" = "repo:ejc3@1694850/sandbox-bench@1488163181:ref:refs/heads/main"
        }
      }
    }]
  })
  tags = { Name = "sandbox-bench-runner", Project = "sandbox-bench" }
}

resource "aws_iam_role_policy" "sandbox_bench_runner" {
  count = local.sandbox_bench_enabled ? 1 : 0
  name  = "sandbox-bench-runner-least-priv"
  role  = aws_iam_role.sandbox_bench_runner[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReadSandboxBenchProvidersSecretOnly"
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = aws_secretsmanager_secret.sandbox_bench_providers[0].arn
      },
      {
        Sid    = "InvokeAndCycleProbeLambdaOnly"
        Effect = "Allow"
        Action = [
          "lambda:InvokeFunction",
          "lambda:GetFunctionConfiguration",
          "lambda:UpdateFunctionConfiguration",
        ]
        Resource = aws_lambda_function.sandbox_bench_probe[0].arn
      },
      {
        Sid      = "ReadPublicAl2023AmiParam"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = [for r in local.sandbox_bench_regions : "arn:aws:ssm:${r}::parameter/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"]
      },
      {
        Sid      = "ReadSpotPricesAndSsmStatus"
        Effect   = "Allow"
        Action   = ["ec2:DescribeSpotPriceHistory", "ec2:DescribeInstances", "ssm:DescribeInstanceInformation", "ssm:GetCommandInvocation"]
        Resource = "*"
      },
      {
        # The instance carries exactly the tags ejc3/sandbox-bench sets (Name, Project, Purpose): no other key, so a
        # benchmark box can never pose as a box other systems find by tag (Name=nextjs-dev, Role=github-runner).
        Sid    = "RunTaggedSmallSpotInstances"
        Effect = "Allow"
        Action = ["ec2:RunInstances"]
        Resource = [
          "arn:aws:ec2:us-east-2:${local.sandbox_bench_account}:instance/*",
          "arn:aws:ec2:us-west-1:${local.sandbox_bench_account}:instance/*",
        ]
        Condition = {
          StringEquals = {
            "aws:RequestTag/Project" = "sandbox-bench"
            "ec2:InstanceType"       = ["c7i.large", "c6a.large", "c6i.large", "c7a.large"]
            "ec2:InstanceMarketType" = "spot"
            "ec2:MetadataHttpTokens" = "required"
          }
          StringEqualsIfExists        = { "aws:RequestTag/Purpose" = "sandbox-bench" }
          StringLike                  = { "aws:RequestTag/Name" = "sandbox-bench-*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = local.sandbox_bench_tag_keys }
        }
      },
      {
        # The launch's root volume. The benchmark does not tag it, and a required request tag here would refuse every
        # launch; any tag it is given is held to the same keys as the instance.
        Sid    = "RunInstancesRootVolume"
        Effect = "Allow"
        Action = ["ec2:RunInstances"]
        Resource = [
          "arn:aws:ec2:us-east-2:${local.sandbox_bench_account}:volume/*",
          "arn:aws:ec2:us-west-1:${local.sandbox_bench_account}:volume/*",
        ]
        Condition = {
          "ForAllValues:StringEquals" = { "aws:TagKeys" = local.sandbox_bench_tag_keys }
        }
      },
      {
        # Amazon's own images only (the public AL2023 parameter resolves to one), never a community or private AMI.
        Sid      = "RunInstancesAmazonImagesOnly"
        Effect   = "Allow"
        Action   = ["ec2:RunInstances"]
        Resource = ["arn:aws:ec2:us-east-2::image/*", "arn:aws:ec2:us-west-1::image/*"]
        Condition = {
          StringEquals = { "ec2:Owner" = "amazon" }
        }
      },
      {
        Sid    = "RunInstancesNetwork"
        Effect = "Allow"
        Action = ["ec2:RunInstances"]
        Resource = [
          "arn:aws:ec2:us-east-2:${local.sandbox_bench_account}:network-interface/*",
          "arn:aws:ec2:us-west-1:${local.sandbox_bench_account}:network-interface/*",
          aws_subnet.ohio_runner[0].arn,
          aws_security_group.ohio_runner_app[0].arn,
          aws_subnet.runner[0].arn,
          aws_security_group.runner_app[0].arn,
        ]
      },
      {
        Sid    = "TagOnRunInstancesOnly"
        Effect = "Allow"
        Action = ["ec2:CreateTags"]
        Resource = [
          "arn:aws:ec2:us-east-2:${local.sandbox_bench_account}:instance/*",
          "arn:aws:ec2:us-west-1:${local.sandbox_bench_account}:instance/*",
          "arn:aws:ec2:us-east-2:${local.sandbox_bench_account}:volume/*",
          "arn:aws:ec2:us-west-1:${local.sandbox_bench_account}:volume/*",
        ]
        Condition = {
          StringEquals = { "ec2:CreateAction" = "RunInstances" }
          StringEqualsIfExists = {
            "aws:RequestTag/Project" = "sandbox-bench"
            "aws:RequestTag/Purpose" = "sandbox-bench"
          }
          StringLikeIfExists          = { "aws:RequestTag/Name" = "sandbox-bench-*" }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = local.sandbox_bench_tag_keys }
        }
      },
      {
        Sid      = "PassOnlySandboxBenchInstanceRole"
        Effect   = "Allow"
        Action   = ["iam:PassRole"]
        Resource = aws_iam_role.sandbox_bench_instance[0].arn
        Condition = {
          StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" }
        }
      },
      {
        Sid         = "NeverPassAnyOtherRole"
        Effect      = "Deny"
        Action      = ["iam:PassRole"]
        NotResource = aws_iam_role.sandbox_bench_instance[0].arn
      },
      {
        Sid      = "TerminateOnlySandboxBenchInstances"
        Effect   = "Allow"
        Action   = ["ec2:TerminateInstances"]
        Resource = [for r in local.sandbox_bench_regions : "arn:aws:ec2:${r}:${local.sandbox_bench_account}:instance/*"]
        Condition = {
          StringEquals = { "ec2:ResourceTag/Project" = "sandbox-bench" }
        }
      },
      {
        Sid      = "SsmSendCommandDocument"
        Effect   = "Allow"
        Action   = ["ssm:SendCommand"]
        Resource = [for r in local.sandbox_bench_regions : "arn:aws:ssm:${r}::document/AWS-RunShellScript"]
      },
      {
        Sid      = "SsmSendCommandOnlySandboxBenchInstances"
        Effect   = "Allow"
        Action   = ["ssm:SendCommand"]
        Resource = [for r in local.sandbox_bench_regions : "arn:aws:ec2:${r}:${local.sandbox_bench_account}:instance/*"]
        Condition = {
          StringEquals = { "ssm:resourceTag/Project" = "sandbox-bench" }
        }
      },
    ]
  })
}

output "sandbox_bench" {
  value = local.sandbox_bench_enabled ? {
    runner_role_arn  = aws_iam_role.sandbox_bench_runner[0].arn
    providers_secret = aws_secretsmanager_secret.sandbox_bench_providers[0].name
    probe_lambda_arn = aws_lambda_function.sandbox_bench_probe[0].arn
    instance_profile = aws_iam_instance_profile.sandbox_bench_instance[0].name
    ohio_subnet_id   = aws_subnet.ohio_runner[0].id
    ohio_sg_id       = aws_security_group.ohio_runner_app[0].id
    west_subnet_id   = aws_subnet.runner[0].id
    west_sg_id       = aws_security_group.runner_app[0].id
  } : null
}
