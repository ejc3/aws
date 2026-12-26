# family-watch.tf -- tells the owner when a protection of Family's accounts is changed.
#
# WHY (dolphin-labs #8592, a condition before the first real household): the organization's rules stop a key of Family's from being
# deleted, and a copy of its database from leaving, whoever administers the account. Taking one off, or changing it, is one call
# here, and nothing told anybody.
#
# WHAT: scripts/family-watch.py turns each such call into one plain sentence (who, what, when), and says whether somebody announced
# it. It goes to the topic of the other security messages (cost-alerts: the email, and Telegram). This part is the organization's
# rules, for all of Family's accounts. The accounts' own roles and mail are family-watch-accounts.tf.
#
#   AWS records calls to Organizations and IAM in us-east-1, whoever makes them and from wherever
#     -> the rule there -> the bus here -> the function -> the topic
#
# EXPECTED OR NOT: scripts/family-announce.sh says beforehand what will be changed, for at most two hours. Whoever applies a reviewed
# change to these rules runs it first. The words are part of the message, so that the owner can compare.
#
# IF THIS STOPS: the function sends itself a probe along the same way every hour. When it arrives, the function looks at everything a
# report needs, and reports what got stuck on the way: an event that EventBridge couldn't deliver, or that it couldn't send before. Only
# then the probe counts, and an alarm goes off when three are missing. The probe does not show that AWS still writes its records, nor
# that the pattern for them is right: the trail has alarms of its own (security-forward-audit), and AGENTS.md has a try after a change.
#
# NOT HERE: what somebody does inside one of Family's accounts, such as leaving the organization or closing it as its root user. AWS
# records that in that account. family-watch-accounts.tf reads it from the organization's trail.
#
# It reports; it stops nothing. Whoever administers this account can switch it off, as every alarm here.
#
# COST: under a dollar a month (1 alarm, 1 metric).

locals {
  family_watch_accounts = {
    staging    = module.family_account
    production = module.family_prod_account
    backup     = module.family_backup_account
  }
  # Each account and the group it is in, by the name a person knows.
  family_watch_places = merge([for name, account in local.family_watch_accounts : {
    (account.account_id)             = name
    (account.organizational_unit_id) = name
  }]...)

  # Each organization policy made for one of Family's accounts, by its id. A test fails for one that is missing.
  family_watch_rules = merge(concat(
    [for account in values(local.family_watch_accounts) : account.organization_policies],
    [for broker in module.family_key_broker_stage : broker.organization_policies],
    [for locks in module.family_key_locks_stage : locks.organization_policies],
    [for broker in module.family_key_broker_prod : broker.organization_policies], # none while it is off
    [for locks in module.family_key_locks_prod : locks.organization_policies],
    [{ for policy in aws_organizations_policy.family_prod_key_alarm_guard : policy.id => policy.name }],
    [for key in module.family_prod_database_key : key.organization_policies],
    [for copies in module.family_key_copies_stage : copies.organization_policies],
    [for copies in module.family_key_copies_prod : copies.organization_policies],
    [for restores in module.family_restore_rules : restores.organization_policies],

    [for recovery in module.family_recovery_key_stage : recovery.organization_policies],
    [for recovery in module.family_recovery_key_prod : recovery.organization_policies],
    [for owner in module.family_owner_sign_in_stage : owner.organization_policies],
    [for owner in module.family_owner_sign_in_prod : owner.organization_policies],
    [{ for policy in concat([aws_organizations_policy.family_snapshots_stay, aws_organizations_policy.family_backup_takes_no_snapshot,
      aws_organizations_policy.family_prod_mail_settings, aws_organizations_policy.family_mail_keeps_no_copy],
    aws_organizations_policy.family_backup_ledger) : policy.id => policy.name }],
  )...)

  # Whether the alarm below tells anybody. It was off for the first apply, which had no probe yet, and was switched on once
  # ProbeArrived had values. Whether messages reach the owner is shown by a test alarm (AGENTS.md, "Family's protections are watched"), and not by this.
  family_watch_armed = true

  # A deleted rule is not here: AWS deletes none that is still on an account.
  family_watch_organization_events = [
    "AttachPolicy", "DetachPolicy", "UpdatePolicy",
    "DisablePolicyType", "EnablePolicyType",
    "CloseAccount", "MoveAccount", "RemoveAccountFromOrganization",
    "DeleteResourcePolicy", "PutResourcePolicy",
    # IAM's, and recorded in us-east-1 too: they make it possible to take on root's powers in the other accounts.
    "EnableOrganizationsRootCredentialsManagement", "EnableOrganizationsRootSessions",
  ]
  # Where an event waits that was not reported.
  family_watch_queues = {
    us-east-1        = aws_sqs_queue.family_watch_undelivered_source
    (var.aws_region) = aws_sqs_queue.family_watch_undelivered
    failed           = aws_sqs_queue.family_watch_failed
  }
  family_watch_pattern = jsonencode({
    "$or" = [
      {
        source        = ["aws.organizations", "aws.iam"]
        "detail-type" = ["AWS API Call via CloudTrail"]
        detail        = { eventName = local.family_watch_organization_events }
      },
      { source = ["family.watch"] },
    ]
  })
}

data "archive_file" "family_watch" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-watch.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-watch.py")
  }
}

resource "aws_ssm_parameter" "family_watch_announced" {
  name        = "/security/family-watch/announced"
  description = "What somebody said would be changed in Family's protections, and until when (scripts/family-announce.sh). No secret."
  type        = "String"
  value       = jsonencode({ what = "", from = "1970-01-01T00:00:00Z", until = "1970-01-01T00:00:00Z" })
  lifecycle { ignore_changes = [value] }
}

# ---------------------------------------------------------------- from us-east-1 to here
resource "aws_cloudwatch_event_bus" "family_watch" {
  name = "family-watch"
}

resource "aws_cloudwatch_event_rule" "family_watch_source" {
  provider      = aws.dr
  name          = "family-watch"
  description   = "Changes to the organization's rules, and this check's own probe, to the bus family-watch in ${var.aws_region}"
  event_pattern = local.family_watch_pattern
}

resource "aws_iam_role" "family_watch_forward" {
  name = "family-watch-forward"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnEquals    = { "aws:SourceArn" = aws_cloudwatch_event_rule.family_watch_source.arn }
      }
    }]
  })
}

resource "aws_iam_role_policy" "family_watch_forward" {
  name = "to-the-family-watch-bus"
  role = aws_iam_role.family_watch_forward.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:PutEvents"
      Resource = aws_cloudwatch_event_bus.family_watch.arn
    }]
  })
}

resource "aws_cloudwatch_event_target" "family_watch_forward" {
  provider  = aws.dr
  rule      = aws_cloudwatch_event_rule.family_watch_source.name
  target_id = "family-watch-bus"
  arn       = aws_cloudwatch_event_bus.family_watch.arn
  role_arn  = aws_iam_role.family_watch_forward.arn
  dead_letter_config { arn = aws_sqs_queue.family_watch_undelivered_source.arn }
  depends_on = [aws_iam_role_policy.family_watch_forward, aws_sqs_queue_policy.family_watch_undelivered_source]
}

resource "aws_cloudwatch_event_rule" "family_watch" {
  name           = "family-watch-report"
  event_bus_name = aws_cloudwatch_event_bus.family_watch.name
  event_pattern  = local.family_watch_pattern
}

resource "aws_cloudwatch_event_target" "family_watch" {
  event_bus_name = aws_cloudwatch_event_bus.family_watch.name
  rule           = aws_cloudwatch_event_rule.family_watch.name
  target_id      = "family-watch"
  arn            = aws_lambda_function.family_watch.arn
  dead_letter_config { arn = aws_sqs_queue.family_watch_undelivered.arn }
  depends_on = [aws_sqs_queue_policy.family_watch_undelivered]
}

# What EventBridge can't deliver waits here, in the Region of its rule, until the next hourly run reports it.
resource "aws_sqs_queue" "family_watch_undelivered_source" {
  provider                  = aws.dr
  name                      = "family-watch-undelivered"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "family_watch_undelivered_source" {
  provider  = aws.dr
  queue_url = aws_sqs_queue.family_watch_undelivered_source.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.family_watch_undelivered_source.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.family_watch_source.arn } }
    }]
  })
}

resource "aws_sqs_queue" "family_watch_undelivered" {
  name                      = "family-watch-undelivered"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "family_watch_undelivered" {
  queue_url = aws_sqs_queue.family_watch_undelivered.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.family_watch_undelivered.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.family_watch.arn } }
    }]
  })
}

# ---------------------------------------------------------------- the function
resource "aws_iam_role" "family_watch" {
  name = "family-watch"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_cloudwatch_log_group" "family_watch" {
  name              = "/aws/lambda/family-watch"
  retention_in_days = 90
}

resource "aws_iam_role_policy" "family_watch" {
  name = "read-the-rules-and-report"
  role = aws_iam_role.family_watch.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # What a rule is called and whom it is for: never a change.
        Effect   = "Allow"
        Action   = ["organizations:DescribePolicy", "organizations:ListTargetsForPolicy"]
        Resource = "*"
      },
      { Effect = "Allow", Action = "ssm:GetParameterHistory", Resource = aws_ssm_parameter.family_watch_announced.arn },
      { Effect = "Allow", Action = ["sns:GetTopicAttributes", "sns:Publish"], Resource = aws_sns_topic.cost_alerts.arn },
      { Effect = "Allow", Action = "sqs:SendMessage", Resource = aws_sqs_queue.family_watch_failed.arn },
      {
        Effect   = "Allow"
        Action   = ["sqs:DeleteMessage", "sqs:ReceiveMessage"]
        Resource = [for queue in local.family_watch_queues : queue.arn]
      },
      {
        Effect    = "Allow"
        Action    = "events:PutEvents"
        Resource  = "arn:aws:events:us-east-1:${data.aws_caller_identity.current.account_id}:event-bus/default"
        Condition = { StringEquals = { "events:source" = "family.watch" } }
      },
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "Family/Watch" } }
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.family_watch.arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "family_watch" {
  function_name    = "family-watch"
  role             = aws_iam_role.family_watch.arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 120
  memory_size      = 128
  filename         = data.archive_file.family_watch.output_path
  source_code_hash = data.archive_file.family_watch.output_base64sha256
  environment {
    variables = {
      SNS_TOPIC_ARN       = aws_sns_topic.cost_alerts.arn
      ANNOUNCED_PARAMETER = aws_ssm_parameter.family_watch_announced.name
      PROBE_REGION        = "us-east-1"
      FAMILY              = jsonencode(local.family_watch_places)
      PEOPLE              = jsonencode({ (aws_iam_role.jumpbox_admin[0].name) = "the owner's jumpbox" })
      OURS                = jsonencode(local.family_watch_rules)
      QUEUES              = jsonencode([for name, queue in local.family_watch_queues : [name == "failed" ? var.aws_region : name, queue.url]])
      A_RULE              = aws_organizations_policy.family_snapshots_stay.id
    }
  }
  tags       = { Name = "family-watch" }
  depends_on = [aws_cloudwatch_log_group.family_watch, aws_iam_role_policy.family_watch]
}

resource "aws_lambda_permission" "family_watch" {
  for_each      = { report = aws_cloudwatch_event_rule.family_watch.arn, probe = aws_cloudwatch_event_rule.family_watch_probe.arn }
  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_watch.function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value
}

# What could not be reported after three tries, until the next hourly run tries again.
resource "aws_sqs_queue" "family_watch_failed" {
  name                      = "family-watch-failed"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_lambda_function_event_invoke_config" "family_watch" {
  function_name                = aws_lambda_function.family_watch.function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 3600
  destination_config {
    on_failure { destination = aws_sqs_queue.family_watch_failed.arn }
  }
}

# ---------------------------------------------------------------- is it still looking
resource "aws_cloudwatch_event_rule" "family_watch_probe" {
  name                = "family-watch-probe"
  schedule_expression = "rate(1 hour)"
}

resource "aws_cloudwatch_event_target" "family_watch_probe" {
  rule      = aws_cloudwatch_event_rule.family_watch_probe.name
  target_id = "family-watch"
  arn       = aws_lambda_function.family_watch.arn
  input     = jsonencode({ probe = true })
}

resource "aws_cloudwatch_metric_alarm" "family_watch_silent" {
  alarm_name          = "family-watch-silent"
  alarm_description   = "A change to Family's protections may not be reported now. The hourly test of that has failed for three hours: something it needs doesn't answer, or a change could not be sent. See family-watch.tf."
  namespace           = "Family/Watch"
  metric_name         = "ProbeArrived"
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  actions_enabled     = local.family_watch_armed
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}
