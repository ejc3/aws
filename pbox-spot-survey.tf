# pbox-spot-survey.tf -- a nightly survey of spot availability and price for every pbox flavor.
#
# WHY (owner, 2026-12-05: "a nightly job that refreshes spot availability and have the pbox script ... give it context to
# select the price / performance with reasonable availability"): `pbox up FLAVOR` launches spot, and which flavor finds
# capacity, at what price, changes by the day and by the AZ. Agents choose the flavor from `pbox flavors`, which printed
# only a fixed price from October. Now it also prints what this survey last measured.
#
# WHAT: scripts/pbox-spot-survey.py, every night at 10:00 UTC (02:00 Pacific). For each flavor in local.pbox_flavors and
# each region a pbox launches in (home, local.parallel_box_region, and the fallback sites, pbox-fallback.tf):
#   - the spot placement score (1-10) of each AZ for one instance of any of the flavor's types (GetSpotPlacementScores,
#     the question `pbox capacity` asks live), and
#   - the current spot price of the flavor's cheapest type in each AZ (DescribeSpotPriceHistory, Linux/UNIX).
# It writes the home AZ's and the best three other AZs' [score, az, $/hr, type] per flavor to /infra/pbox-spot (us-west-1,
# beside /infra/parallel-box; about 4 KB, so the Advanced tier). scripts/parallel-box.sh reads it for its menu, and
# shows its age; a survey older than two days is shown as stale. The dev boxes may read it (applied-status.tf): it is
# prices and scores, no secret.
#
# The role may read offerings, AZs, spot prices and placement scores (none can be resource scoped), write that one
# parameter and its own log group: nothing else. A failed flavor is published with its error and fails the run, so
# the Errors alarm (cost-alerts) says so; two missed nights fire the staleness alarm.
#
# `aws lambda invoke --function-name pbox-spot-survey --payload '{"dry_run": true}' --cli-binary-format raw-in-base64-out
# /dev/stdout` surveys and writes nothing.

locals {
  # Home first, then every fallback region not already named.
  pbox_spot_survey_regions = distinct(concat([local.parallel_box_region], sort(keys(local.pbox_fallback_regions))))
}

resource "aws_ssm_parameter" "pbox_spot" {
  name        = "/infra/pbox-spot"
  description = "Nightly spot placement scores and prices for each pbox flavor (pbox-spot-survey.tf); read by scripts/parallel-box.sh"
  type        = "String"
  tier        = "Advanced"
  value       = jsonencode({ generated_at = null, flavors = {} })

  lifecycle {
    # The survey writes it every night.
    ignore_changes = [value]
  }
}

data "archive_file" "pbox_spot_survey" {
  type        = "zip"
  output_path = "${path.module}/.terraform/pbox-spot-survey.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/pbox-spot-survey.py")
  }
}

resource "aws_iam_role" "pbox_spot_survey" {
  name = "pbox-spot-survey"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "pbox_spot_survey" {
  name = "pbox-spot-survey"
  role = aws_iam_role.pbox_spot_survey.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Read-only questions about EC2 capacity and prices; none of these can be resource scoped.
        Sid    = "AskAboutSpot"
        Effect = "Allow"
        Action = ["ec2:GetSpotPlacementScores", "ec2:DescribeSpotPriceHistory", "ec2:DescribeInstanceTypeOfferings",
        "ec2:DescribeAvailabilityZones"]
        Resource = "*"
      },
      {
        Sid      = "WriteTheSurvey"
        Effect   = "Allow"
        Action   = "ssm:PutParameter"
        Resource = aws_ssm_parameter.pbox_spot.arn
      },
      {
        Sid      = "ItsOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.pbox_spot_survey.arn}:*"
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "pbox_spot_survey" {
  name              = "/aws/lambda/pbox-spot-survey"
  retention_in_days = 30
}

resource "aws_lambda_function" "pbox_spot_survey" {
  function_name    = "pbox-spot-survey"
  role             = aws_iam_role.pbox_spot_survey.arn
  handler          = "index.lambda_handler"
  runtime          = "python3.12"
  timeout          = 300
  memory_size      = 256
  filename         = data.archive_file.pbox_spot_survey.output_path
  source_code_hash = data.archive_file.pbox_spot_survey.output_base64sha256

  environment {
    variables = {
      REGIONS          = join(",", local.pbox_spot_survey_regions)
      HOME_REGION      = local.parallel_box_region
      HOME_AZ          = local.ohio_pbox_az
      FLAVORS          = jsonencode(local.pbox_flavors)
      PARAMETER        = aws_ssm_parameter.pbox_spot.name
      PARAMETER_REGION = var.aws_region
    }
  }

  depends_on = [aws_cloudwatch_log_group.pbox_spot_survey]
}

resource "aws_cloudwatch_event_rule" "pbox_spot_survey" {
  name                = "pbox-spot-survey"
  description         = "Nightly spot placement scores and prices for each pbox flavor"
  schedule_expression = "cron(0 10 * * ? *)"
}

resource "aws_cloudwatch_event_target" "pbox_spot_survey" {
  rule = aws_cloudwatch_event_rule.pbox_spot_survey.name
  arn  = aws_lambda_function.pbox_spot_survey.arn
}

resource "aws_lambda_permission" "pbox_spot_survey" {
  statement_id  = "AllowNightlySchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.pbox_spot_survey.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.pbox_spot_survey.arn
}

# A failed night (a flavor's question failed, or the run crashed), or two nights with no run at all.
resource "aws_cloudwatch_metric_alarm" "pbox_spot_survey_errors" {
  alarm_name          = "pbox-spot-survey-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  threshold           = 1
  alarm_description   = "The nightly pbox spot survey failed: pbox flavors shows an older survey. Read /aws/lambda/pbox-spot-survey."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.pbox_spot_survey.function_name }
  statistic           = "Sum"
  period              = 86400
  treat_missing_data  = "notBreaching"
}

resource "aws_cloudwatch_metric_alarm" "pbox_spot_survey_silent" {
  alarm_name          = "pbox-spot-survey-silent"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 1
  alarm_description   = "The nightly pbox spot survey has not run for two days: pbox flavors shows a stale survey."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  namespace           = "AWS/Lambda"
  metric_name         = "Invocations"
  dimensions          = { FunctionName = aws_lambda_function.pbox_spot_survey.function_name }
  statistic           = "Sum"
  period              = 86400
  treat_missing_data  = "breaching"
}
