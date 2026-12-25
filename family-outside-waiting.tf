# family-outside-waiting.tf -- a case in Family's key directory that waits for a person is told every day, until it's settled (ejc3/aws#1616).
#
# WHY: a CloudWatch alarm speaks once when it begins. Such a case has a day by which somebody has to decide, so once isn't enough.
#
# WHAT: scripts/family-waiting.py every hour, for each environment whose line it reads (`line`). From 16:00 UTC on (8 or 9 in
# the morning in California) its next good run sends one message if anything is on: how many cases wait, by which day somebody has to decide, and which alarms are on. In any other
# hour it sends one only if there are more cases, the day has come nearer, or a number says something new or stopped coming: a job that has stopped, something overdue, mails that don't go out. What was told is in one parameter. What can't be read is said and never counts as none.
#
# WHERE THE COUNT AND THE DAY COME FROM: not from the directory's health page, which in production answers everybody. The directory writes them into the line that
# it sends each minute to a log in the account of its key copies, which are therefore on first (family-key-copies.tf). The function
# reads that one log with a role there that can do nothing else. A line that stops coming, or that has no numbers, is told and never counts as none.
#
# COST, list prices: $0.20 a month for its own alarm, for all environments together, and cents for calls and logs. The numbers cost nothing, since they aren't CloudWatch's own.

locals {
  # Each environment in two steps. line: the directory's version there writes how its deletions and its mails stand into its minute's line, and the key copies are on.
  # job: the job that carries out deletions is on there, so from then on "off" is a fault. Before real people can delete anything.
  family_waiting_reads_of = {
    stage = { line = false, job = false }
    prod  = { line = false, job = false }
  }
  family_waiting_sites = { for env, one in local.family_waiting_reads_of : env => {
    name = local.family_outside_identity[env].says
    job  = one.job
    role = local.family_waiting_roles[env]
    log  = local.family_waiting_logs[env]
    # the outside watcher's, once it asks this directory
    alarms = !contains(keys(local.family_outside_identity_on), env) ? [] : concat(
      [aws_cloudwatch_metric_alarm.family_outside_identity[env].alarm_name, aws_cloudwatch_metric_alarm.family_outside_identity_certificate[env].alarm_name],
      [for key, alarm in local.family_outside_identity_word_alarms : aws_cloudwatch_metric_alarm.family_outside_identity_words[key].alarm_name if alarm.env == env],
    )
  } if one.line }
  family_waiting             = length(local.family_waiting_sites) > 0 ? 1 : 0
  family_waiting_reads_there = { for env, one in local.family_waiting_reads_of : env => one.line ? 1 : 0 }

  family_waiting_role = "family-waiting-numbers"
  # as modules/family-key-copies names them
  family_waiting_logs = { for env in ["stage", "prod"] : env => "/family/family-${env}-key-copies" }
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
      Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
      Action    = "sts:AssumeRole"
      # By its name: naming the role itself would keep its inner id, and shut out one that was made anew.
      Condition = { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/family-waiting" } }
    }]
  })
  # The one stream that the directory writes, in its own account.
  family_waiting_reads = { for env, account in { stage = module.family_account.account_id, prod = module.family_backup_account.account_id } : env => jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadTheMinutesLine"
      Effect   = "Allow"
      Action   = "logs:GetLogEvents"
      Resource = "arn:aws:logs:${var.aws_region}:${account}:log-group:${local.family_waiting_logs[env]}:log-stream:directory"
    }]
  }) }
}

check "family_waiting_has_its_line" {
  assert {
    condition     = !local.family_waiting_reads_of.stage.line || var.family_key_copies_stage_enabled
    error_message = "The daily look is on for staging, and the copies of its keys are off: there is no log to read (family-key-copies.tf)."
  }
}

check "family_waiting_reads_before_it_expects" {
  assert {
    condition     = alltrue([for one in values(local.family_waiting_reads_of) : one.line || !one.job])
    error_message = "job is on for an environment whose line isn't read (line): nobody would hear that the job is off."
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
      {
        Sid      = "RememberWhatWasTold"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter", "ssm:PutParameter"]
        Resource = aws_ssm_parameter.family_waiting[0].arn
      },
      ], [for env, site in local.family_waiting_sites : {
        Sid      = "ReadTheNumbersOf${title(env)}"
        Effect   = "Allow"
        Action   = "sts:AssumeRole"
        Resource = local.family_waiting_roles[env]
    }])
  })
}

# What was told last: times, counts and days, and no household or person. Empty means that nothing was, and then everything is told.
resource "aws_ssm_parameter" "family_waiting" {
  count       = local.family_waiting
  name        = "/family-outside/waiting-told"
  description = "What the function family-waiting told last. Written by it alone (family-outside-waiting.tf)."
  type        = "String"
  value       = "{}"
  lifecycle {
    ignore_changes = [value, description] # the function writes it anew, without one
  }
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
      TOLD     = aws_ssm_parameter.family_waiting[0].name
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

# Run again after a failure, and the next hour makes up for it too: what was sent is remembered.
resource "aws_lambda_function_event_invoke_config" "family_waiting" {
  count                  = local.family_waiting
  function_name          = aws_lambda_function.family_waiting[0].function_name
  maximum_retry_attempts = 2
}

# Two hours without a clean run. One would be the schedule's own interval, and a run a minute late a false alarm.
resource "aws_cloudwatch_metric_alarm" "family_waiting_silent" {
  count               = local.family_waiting
  alarm_name          = "family-waiting-silent"
  alarm_description   = "Nobody has looked for two hours whether something in Family waits for a person, or not everything could be read, so the daily message may be missing or incomplete. The log of the function family-waiting says why. Run it by hand with {\"test\": true}."
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  evaluation_periods  = 2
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

# ------------------------------------------------------------ the role that reads the line, in the copies' account
resource "aws_iam_role" "family_waiting_numbers_stage" {
  provider             = aws.family
  count                = local.family_waiting_reads_there.stage
  name                 = local.family_waiting_role
  description          = "Reads the log of the key directory's minute and nothing else, for the main account's family-waiting (ejc3/aws family-outside-waiting.tf)"
  assume_role_policy   = local.family_waiting_trust
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "family_waiting_numbers_stage" {
  provider = aws.family
  count    = local.family_waiting_reads_there.stage
  name     = "read-the-minutes-line"
  role     = aws_iam_role.family_waiting_numbers_stage[0].id
  policy   = local.family_waiting_reads.stage
}

resource "aws_iam_role" "family_waiting_numbers_prod" {
  provider             = aws.family_backup
  count                = local.family_waiting_reads_there.prod
  name                 = local.family_waiting_role
  description          = "Reads the log of the key directory's minute and nothing else, for the main account's family-waiting (ejc3/aws family-outside-waiting.tf)"
  assume_role_policy   = local.family_waiting_trust
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "family_waiting_numbers_prod" {
  provider = aws.family_backup
  count    = local.family_waiting_reads_there.prod
  name     = "read-the-minutes-line"
  role     = aws_iam_role.family_waiting_numbers_prod[0].id
  policy   = local.family_waiting_reads.prod
}
