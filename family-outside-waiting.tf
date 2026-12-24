# family-outside-waiting.tf -- a case in Family's key directory that waits for a person is told every day, until it's settled (ejc3/aws#1616).
#
# WHY: a CloudWatch alarm speaks once when it begins. Such a case has a day by which somebody has to decide, so once isn't enough.
#
# WHAT: scripts/family-waiting.py every hour, for each environment that family-outside-identity.tf asks and that has waits_live. At 16:05 UTC (8 or 9 in
# the morning in California) it sends one message if anything is on: how many cases wait, by which day somebody has to decide, and which alarms are on. In any other hour it
# sends one only if a number that has to be there stopped coming. What can't be read is said and never counts as none.
#
# WHERE THE COUNT AND THE DAY COME FROM: not from the directory's health page, which in production answers everybody. The directory sends them as numbers
# into the account of its key copies, which are therefore on first (family-key-copies.tf). `numbers` says that they come. The function reads them with a
# role there that can read numbers and nothing else.
#
# COST, list prices: $0.20 a month for its own alarm, for all environments together; the calls are cents. The numbers themselves are the key copies' (README).

locals {
  family_waiting_numbers = {
    stage = false # the ending job is named there, its version sends EndingWaiting, and the key copies are on
    prod  = false
  }
  family_waiting_sites = { for env, one in local.family_outside_identity_on : env => {
    name    = one.says
    numbers = local.family_waiting_numbers[env]
    role    = local.family_waiting_numbers[env] ? local.family_waiting_roles[env] : null
    alarms = concat(
      [aws_cloudwatch_composite_alarm.family_outside_identity[env].alarm_name],
      [for key, alarm in local.family_outside_identity_word_alarms : aws_cloudwatch_metric_alarm.family_outside_identity_words[key].alarm_name if alarm.env == env],
    )
  } if one.waits_live }
  family_waiting = length(local.family_waiting_sites) > 0 ? 1 : 0

  family_waiting_role = "family-waiting-numbers"
  # the staging account has staging's copies, the backup account production's (family-key-copies.tf)
  family_waiting_roles = {
    stage = "arn:aws:iam::${module.family_account.account_id}:role/${local.family_waiting_role}"
    prod  = "arn:aws:iam::${module.family_backup_account.account_id}:role/${local.family_waiting_role}"
  }
  family_waiting_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TheDailyLookAlone"
      Effect    = "Allow"
      Principal = { AWS = one(aws_iam_role.family_waiting[*].arn) }
      Action    = "sts:AssumeRole"
    }]
  })
  # Takes no resource: every number of that account in this Region, and nothing else.
  family_waiting_reads = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "ReadNumbers"
      Effect    = "Allow"
      Action    = "cloudwatch:GetMetricData"
      Resource  = "*"
      Condition = { StringEquals = { "aws:RequestedRegion" = var.aws_region } }
    }]
  })
}

check "family_waiting_has_its_site" {
  assert {
    condition     = alltrue([for env, on in local.family_waiting_numbers : !on || contains(keys(local.family_waiting_sites), env)])
    error_message = "family_waiting_numbers is on for an environment that the outside watcher doesn't ask yet, or whose waits_live is off: nothing would read the numbers (family-outside-identity.tf)."
  }
}

data "archive_file" "family_waiting" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-waiting.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-waiting.py")
  }
}

resource "aws_iam_role" "family_waiting" {
  count = local.family_waiting
  name  = "family-waiting"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "family_waiting" {
  count = local.family_waiting
  name  = "family-waiting"
  role  = aws_iam_role.family_waiting[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "WriteItsOwnLog"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.family_waiting[0].arn}:*"
      },
      {
        # Decided for all alarms at once, however it is asked.
        Sid       = "ReadTheAlarms"
        Effect    = "Allow"
        Action    = "cloudwatch:DescribeAlarms"
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.aws_region } }
      },
      {
        Sid      = "TellTheOwner"
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.cost_alerts.arn
      },
      ], [for env, site in local.family_waiting_sites : {
        Sid      = "ReadTheNumbersOf${title(env)}"
        Effect   = "Allow"
        Action   = "sts:AssumeRole"
        Resource = local.family_waiting_roles[env]
    } if site.numbers])
  })
}

resource "aws_cloudwatch_log_group" "family_waiting" {
  count             = local.family_waiting
  name              = "/aws/lambda/family-waiting"
  retention_in_days = 30
}

resource "aws_lambda_function" "family_waiting" {
  count            = local.family_waiting
  function_name    = "family-waiting"
  role             = aws_iam_role.family_waiting[0].arn
  handler          = "index.handler"
  runtime          = "python3.13"
  architectures    = ["arm64"]
  timeout          = 120
  memory_size      = 256
  filename         = data.archive_file.family_waiting.output_path
  source_code_hash = data.archive_file.family_waiting.output_base64sha256
  environment {
    variables = {
      SITES    = jsonencode(values(local.family_waiting_sites))
      TOPIC    = aws_sns_topic.cost_alerts.arn
      DAILY_AT = "16"
    }
  }
  tags       = { Name = "family-waiting" }
  depends_on = [aws_cloudwatch_log_group.family_waiting, aws_iam_role_policy.family_waiting]
}

resource "aws_cloudwatch_event_rule" "family_waiting" {
  count               = local.family_waiting
  name                = "family-waiting"
  description         = "Look whether something in Family waits for a person"
  schedule_expression = "cron(5 * * * ? *)"
}

resource "aws_cloudwatch_event_target" "family_waiting" {
  count = local.family_waiting
  rule  = aws_cloudwatch_event_rule.family_waiting[0].name
  arn   = aws_lambda_function.family_waiting[0].arn
}

resource "aws_lambda_permission" "family_waiting" {
  count         = local.family_waiting
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_waiting[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_waiting[0].arn
}

# Not run again after a failure: it may have sent its message already, and the alarm below speaks.
resource "aws_lambda_function_event_invoke_config" "family_waiting" {
  count                  = local.family_waiting
  function_name          = aws_lambda_function.family_waiting[0].function_name
  maximum_retry_attempts = 0
}

# One hour is enough: it may be the hour of the daily message.
resource "aws_cloudwatch_metric_alarm" "family_waiting_silent" {
  count               = local.family_waiting
  alarm_name          = "family-waiting-silent"
  alarm_description   = "Nobody has looked for an hour whether something in Family waits for a person, or not everything could be read, so the daily message may be missing. The log of the function family-waiting says why. Run it by hand with {\"test\": true}."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  metric_query {
    id          = "clean"
    expression  = "FILL(runs, 0) - FILL(errors, 0)"
    label       = "Clean runs"
    return_data = true
  }
  dynamic "metric_query" {
    for_each = { runs = "Invocations", errors = "Errors" }
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/Lambda"
        metric_name = metric_query.value
        dimensions  = { FunctionName = aws_lambda_function.family_waiting[0].function_name }
        period      = 3600
        stat        = "Sum"
      }
    }
  }
}

# ------------------------------------------------------------ the role that reads the numbers, in the copies' account
resource "aws_iam_role" "family_waiting_numbers_stage" {
  provider             = aws.family
  count                = local.family_waiting_numbers.stage ? 1 : 0
  name                 = local.family_waiting_role
  description          = "Reads CloudWatch's numbers and nothing else, for the main account's family-waiting (ejc3/aws family-outside-waiting.tf)"
  assume_role_policy   = local.family_waiting_trust
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "family_waiting_numbers_stage" {
  provider = aws.family
  count    = local.family_waiting_numbers.stage ? 1 : 0
  name     = "read-numbers"
  role     = aws_iam_role.family_waiting_numbers_stage[0].id
  policy   = local.family_waiting_reads
}

resource "aws_iam_role" "family_waiting_numbers_prod" {
  provider             = aws.family_backup
  count                = local.family_waiting_numbers.prod ? 1 : 0
  name                 = local.family_waiting_role
  description          = "Reads CloudWatch's numbers and nothing else, for the main account's family-waiting (ejc3/aws family-outside-waiting.tf)"
  assume_role_policy   = local.family_waiting_trust
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "family_waiting_numbers_prod" {
  provider = aws.family_backup
  count    = local.family_waiting_numbers.prod ? 1 : 0
  name     = "read-numbers"
  role     = aws_iam_role.family_waiting_numbers_prod[0].id
  policy   = local.family_waiting_reads
}
