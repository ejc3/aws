# dolphin-maps-planner.tf
#
# When a person must leave to be on time, worked out while their phone is asleep: dolphin-maps' own engine, native, with the
# whole Bay Area's map in memory, in one Lambda function per environment. The Maps Worker asks it and nothing else can: it has
# no URL, no schedule and no event source. (dolphin-maps docs/design/family-service.md has the contract and the measurements;
# dolphin-maps#2898.)
#
#   dolphin-maps-planner-stage   asked by the Worker dolphin-maps-stage
#   dolphin-maps-planner-prod    asked by the Worker dolphin-maps-prod
#
# WHY NOT THE WORKER. A Worker has 128 MB and the engine with that map needs 391 to 695 MiB as WebAssembly. A map cut down until
# it fits gave a leave-by three minutes late, the one error this must not make. The native engine with the whole map needed
# 481 to 783 MB and 3 to 21 s of CPU a question, loading (1.9 s) included.
#   MEASURED on a dedicated c8g.8xlarge, six trips of 7 to 88 miles, one core. LAMBDA WAS NOT MEASURED. Its
#   processor is ASSUMED older and up to twice as slow, so 6 to 42 s. The staging function is measured, cold and warm, before anything depends on it.
#
# SIZE. 2048 MB: two and a half times the largest measured, and more than the 1,769 MB at which Lambda gives a whole vCPU (the
# engine uses one). 90 s: twice the assumed worst.
#
# WHAT IT GETS AND KEEPS. One JSON question: two positions, a time, and the freeways' speeds now, which the Worker already
# has. It names no person. The function calls nothing: no secret, no bucket, no database, no API. Its role may write its own
# log and nothing else, so it is not in a VPC (which would need network-interface permissions to fence in a function that has
# nothing to reach with). The code logs the outcome and the time taken, never the question or the answer
# (dolphin-maps holds that with a test); X-Ray is off, there is no dead-letter queue, and an asynchronous invocation, which the
# Worker never makes, is not retried or kept past a minute. Logs are kept 30 days.
#
# WHO MAY ASK. A Worker has no AWS identity, so each has an IAM user with one action, lambda:InvokeFunction, on its own
# environment's function (as dolphin-maps-moderation.tf, and beside its keys). Everything is in the DOLPHIN account through
# aws.dolphin, for the reasons there. Terraform writes production's key only into workers-prod/dolphin-maps/terraform and
# staging's only into workers-stage/dolphin-maps/terraform (dolphin-maps-moderation.tf owns those containers' one value), as
# PLANNER_AWS_ACCESS_KEY_ID, PLANNER_AWS_SECRET_ACCESS_KEY, PLANNER_AWS_REGION and PLANNER_FUNCTION. The keys are in state.
#   Rotate: terraform apply -replace='aws_iam_access_key.dolphin_maps_planner_worker["prod"]' (or "stage"), then
#   scripts/workers-prod-secrets.sh dolphin-maps (or scripts/workers-stage-secrets.sh dolphin-maps), after a deploy has finished.
#
# CODE. Terraform makes each function with a stand-in that fails (dolphin-maps-planner/bootstrap) and then leaves its code
# alone. dolphin-maps' deploy-planner.yml, on main only, uploads the program and the map: staging first, where it asks the
# engine's committed test questions and times them, then production. Its role replaces these two functions' code and may ask
# staging's; it can neither ask production's nor change any configuration.
#
# COST (us-west-1, arm64, AWS's price list of 2026-12-01: $0.0000133334 a GB-second, $0.20 a million requests), at 2 GB and the
# assumed 6 to 42 s an answer:
#       10 answers a month     under $0.02
#    1,000 answers a month     $0.16 to $1.12
#  100,000 answers a month     $16 to $112
# and about $0.40 a month for the four alarms. No free tier is counted. Reserved concurrency is the cap that holds whatever goes
# wrong: production's four busy all month would be about $280, staging's one about $70. Past it Lambda refuses at once and
# the Worker says when to ask again. The cost alarm is a notification, not a cap.

locals {
  dolphin_maps_planner_name   = "dolphin-maps-planner"
  dolphin_maps_planner_region = "us-west-1" # the aws.dolphin provider's (a precondition below)

  dolphin_maps_planner = {
    prod  = { worker = "dolphin-maps-prod", concurrency = 4 }
    stage = { worker = "dolphin-maps-stage", concurrency = 1 }
  }

  # An hour that computes for more than an hour in total: about $0.10, $70 a month if it went on. 100,000 answers a month at 20 s
  # would average 46 minutes an hour, so it fires at about that much use; the first months' should be a few minutes a day.
  dolphin_maps_planner_hourly_alarm_ms = 3600000

  # What each Worker is given, merged into its Terraform-written container by dolphin-maps-moderation.tf.
  dolphin_maps_planner_worker_env = {
    for env, p in local.dolphin_maps_planner : env => {
      PLANNER_AWS_ACCESS_KEY_ID     = aws_iam_access_key.dolphin_maps_planner_worker[env].id
      PLANNER_AWS_SECRET_ACCESS_KEY = aws_iam_access_key.dolphin_maps_planner_worker[env].secret
      PLANNER_AWS_REGION            = local.dolphin_maps_planner_region
      PLANNER_FUNCTION              = aws_lambda_function.dolphin_maps_planner[env].function_name
    }
  }
}

# -------------------------------------------------------------------------------------
# The functions
# -------------------------------------------------------------------------------------

data "archive_file" "dolphin_maps_planner_placeholder" {
  type             = "zip"
  output_file_mode = "0664"
  source_file      = "${path.module}/dolphin-maps-planner/bootstrap"
  output_path      = "${path.module}/.terraform/dolphin-maps-planner-placeholder.zip"
}

resource "aws_cloudwatch_log_group" "dolphin_maps_planner" {
  provider          = aws.dolphin
  for_each          = local.dolphin_maps_planner
  name              = "/aws/lambda/${local.dolphin_maps_planner_name}-${each.key}"
  retention_in_days = 30
  tags              = { Name = "${local.dolphin_maps_planner_name}-${each.key}", Project = "dolphin-maps" }
}

resource "aws_iam_role" "dolphin_maps_planner" {
  provider = aws.dolphin
  for_each = local.dolphin_maps_planner
  name     = "${local.dolphin_maps_planner_name}-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = "${local.dolphin_maps_planner_name}-${each.key}", Project = "dolphin-maps" }
}

resource "aws_iam_role_policy" "dolphin_maps_planner" {
  provider = aws.dolphin
  for_each = local.dolphin_maps_planner
  name     = "own-log"
  role     = aws_iam_role.dolphin_maps_planner[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "WriteOwnLogOnly"
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.dolphin_maps_planner[each.key].arn}:*"
    }]
  })
}

resource "aws_lambda_function" "dolphin_maps_planner" {
  provider                       = aws.dolphin
  for_each                       = local.dolphin_maps_planner
  function_name                  = "${local.dolphin_maps_planner_name}-${each.key}"
  description                    = "When to leave to be on time: dolphin-maps' engine with the Bay Area's map, asked by the Worker ${each.value.worker} only (ejc3/aws dolphin-maps-planner.tf)"
  role                           = aws_iam_role.dolphin_maps_planner[each.key].arn
  handler                        = "bootstrap"
  runtime                        = "provided.al2023"
  architectures                  = ["arm64"]
  timeout                        = 90
  memory_size                    = 2048
  reserved_concurrent_executions = each.value.concurrency
  filename                       = data.archive_file.dolphin_maps_planner_placeholder.output_path

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.dolphin_maps_planner[each.key].name
  }

  tags = { Name = "${local.dolphin_maps_planner_name}-${each.key}", Project = "dolphin-maps" }

  lifecycle {
    # deploy-planner.yml owns the code; Terraform owns everything else.
    ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]
    # The Workers are told this region, and the Dolphin account's SCP denies any other than its three.
    precondition {
      condition     = var.aws_region == local.dolphin_maps_planner_region && contains(local.dolphin_security_regions, local.dolphin_maps_planner_region)
      error_message = "The planner is made in the aws.dolphin provider's region, which must be local.dolphin_maps_planner_region and one the Dolphin account's SCP allows (dolphin-region-scp.tf)."
    }
  }
}

# The Worker waits for its answer. An asynchronous invocation would leave a question in Lambda's queue: not retried, gone in a minute.
resource "aws_lambda_function_event_invoke_config" "dolphin_maps_planner" {
  provider                     = aws.dolphin
  for_each                     = local.dolphin_maps_planner
  function_name                = aws_lambda_function.dolphin_maps_planner[each.key].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 60
}

# -------------------------------------------------------------------------------------
# The Workers' credentials: one user each, one action, one function
# -------------------------------------------------------------------------------------

resource "aws_iam_user" "dolphin_maps_planner_worker" {
  provider = aws.dolphin
  for_each = local.dolphin_maps_planner
  name     = "${local.dolphin_maps_planner_name}-worker-${each.key}"
  tags     = { Name = "${local.dolphin_maps_planner_name}-worker-${each.key}", Project = "dolphin-maps" }
}

resource "aws_iam_user_policy" "dolphin_maps_planner_worker" {
  provider = aws.dolphin
  for_each = local.dolphin_maps_planner
  name     = "ask-the-planner"
  user     = aws_iam_user.dolphin_maps_planner_worker[each.key].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "AskItsOwnPlannerOnly"
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.dolphin_maps_planner[each.key].arn
    }]
  })
}

resource "aws_iam_access_key" "dolphin_maps_planner_worker" {
  provider = aws.dolphin
  for_each = local.dolphin_maps_planner
  user     = aws_iam_user.dolphin_maps_planner_worker[each.key].name
}

# -------------------------------------------------------------------------------------
# Alarms
# -------------------------------------------------------------------------------------

# Cost: Lambda bills time, so the hour's summed Duration is the hour's bill.
resource "aws_cloudwatch_metric_alarm" "dolphin_maps_planner_cost" {
  provider            = aws.dolphin
  for_each            = local.dolphin_maps_planner
  alarm_name          = "${local.dolphin_maps_planner_name}-${each.key}-cost"
  alarm_description   = "${local.dolphin_maps_planner_name}-${each.key} computed for more than an hour in one hour (about $0.10, $70 a month if it goes on): a loop in the Worker, a leaked key, or real use that has outgrown the estimate in ejc3/aws dolphin-maps-planner.tf. Reserved concurrency caps it."
  namespace           = "AWS/Lambda"
  metric_name         = "Duration"
  dimensions          = { FunctionName = aws_lambda_function.dolphin_maps_planner[each.key].function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = local.dolphin_maps_planner_hourly_alarm_ms
  treat_missing_data  = "notBreaching"
  alarm_actions       = [data.aws_sns_topic.dolphin_alerts.arn]
}

# A question the engine refuses (off the map, no way there) is an answer, not an error. An error is a crash, a timeout or no
# code, and someone is not told when to leave.
resource "aws_cloudwatch_metric_alarm" "dolphin_maps_planner_errors" {
  provider            = aws.dolphin
  for_each            = local.dolphin_maps_planner
  alarm_name          = "${local.dolphin_maps_planner_name}-${each.key}-errors"
  alarm_description   = "${local.dolphin_maps_planner_name}-${each.key} failed three times or more within an hour (a crash, a timeout, or no code deployed): leave-by times are not being worked out. See /aws/lambda/${local.dolphin_maps_planner_name}-${each.key} in the Dolphin account."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.dolphin_maps_planner[each.key].function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 3
  treat_missing_data  = "notBreaching"
  alarm_actions       = [data.aws_sns_topic.dolphin_alerts.arn]
}

# -------------------------------------------------------------------------------------
# Deploy (GitHub OIDC, deploy-planner.yml on dolphin-maps' main)
# -------------------------------------------------------------------------------------

# The Dolphin account's GitHub provider is dolphin-aws' (news.tf): read here, never managed.
data "aws_iam_openid_connect_provider" "dolphin_github" {
  provider = aws.dolphin
  url      = "https://token.actions.githubusercontent.com"
}

resource "aws_iam_role" "dolphin_maps_planner_deploy" {
  provider             = aws.dolphin
  name                 = "${local.dolphin_maps_planner_name}-deploy"
  description          = "Assumed by dolphin-labs-hq/dolphin-maps deploy-planner.yml (main) via GitHub OIDC: replace the two planner functions' code, and ask staging's"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = data.aws_iam_openid_connect_provider.dolphin_github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = local.dolphin_maps_loop_sub
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-maps/.github/workflows/deploy-planner.yml@refs/heads/main"
        }
      }
    }]
  })
  tags = { Name = "${local.dolphin_maps_planner_name}-deploy", Project = "dolphin-maps" }
}

resource "aws_iam_role_policy" "dolphin_maps_planner_deploy" {
  provider = aws.dolphin
  name     = "deploy-planner"
  role     = aws_iam_role.dolphin_maps_planner_deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # The program and the map together are about 20 MB zipped, under the 50 MB a direct upload takes: no bucket.
        Sid      = "UpdateTheFunctionsCode"
        Effect   = "Allow"
        Action   = ["lambda:UpdateFunctionCode", "lambda:GetFunction", "lambda:GetFunctionConfiguration"]
        Resource = [for f in aws_lambda_function.dolphin_maps_planner : f.arn]
      },
      {
        # The engine's committed test questions, and their times, before production takes the same code.
        Sid      = "AskStaging"
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.dolphin_maps_planner["stage"].arn
      },
    ]
  })
}

output "dolphin_maps_planner" {
  description = "For dolphin-labs-hq/dolphin-maps: deploy-planner.yml's repository variables."
  value = {
    AWS_REGION                  = local.dolphin_maps_planner_region
    AWS_PLANNER_DEPLOY_ROLE_ARN = aws_iam_role.dolphin_maps_planner_deploy.arn
    PLANNER_FUNCTION_STAGE      = aws_lambda_function.dolphin_maps_planner["stage"].function_name
    PLANNER_FUNCTION_PROD       = aws_lambda_function.dolphin_maps_planner["prod"].function_name
  }
}
