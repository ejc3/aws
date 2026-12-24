locals {
  alarm_prefix = "arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:"
  raw_topics = {
    ingress = "family-alerts"
    health  = "family-alerts-delivery-health"
  }
  restores_topic_arn = var.restores_topic == null ? null : "arn:aws:sns:${var.region}:${var.account_id}:${var.restores_topic}"
  channels = {
    email    = ["ingress", "health"]
    telegram = ["ingress"]
  }
  subscriptions = {
    for route in flatten([
      for channel, topics in local.channels : [
        for topic in topics : { channel = channel, topic = topic }
      ]
    ]) : "${route.channel}-${route.topic}" => route
  }
}

resource "aws_sns_topic" "raw" {
  for_each = local.raw_topics
  name     = each.value
}

resource "aws_sns_topic_policy" "raw" {
  for_each = aws_sns_topic.raw
  arn      = each.value.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "CloudWatchFromThisAccount"
        Effect    = "Allow"
        Principal = { Service = "cloudwatch.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = each.value.arn
        Condition = {
          StringEquals = { "aws:SourceAccount" = var.account_id }
          ArnLike      = { "aws:SourceArn" = "${local.alarm_prefix}${each.key == "health" ? "family-alerts-*" : "family-*"}" }
        }
      },
      {
        Sid       = "RefuseDirectPublishers"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Publish"
        Resource  = each.value.arn
        Condition = {
          BoolIfExists = { "aws:PrincipalIsAWSService" = "false" }
        }
      },
      {
        Sid       = "RefuseOtherSubscriptionProtocols"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Subscribe"
        Resource  = each.value.arn
        Condition = { StringNotEquals = { "sns:Protocol" = "lambda" } }
      },
      {
        Sid       = "RefuseOtherSubscriptionEndpoints"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Subscribe"
        Resource  = each.value.arn
        Condition = {
          StringNotEquals = {
            "sns:Endpoint" = [
              for channel, topics in local.channels : aws_lambda_function.channel[channel].arn
              if contains(topics, each.key)
            ]
          }
        }
      },
    ]
  })
}

resource "aws_sns_topic" "email" {
  name = "family-alerts-email"
}

resource "aws_sns_topic_policy" "email" {
  arn = aws_sns_topic.email.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "RefusePublishOutsideTheSanitizer"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Publish"
        Resource  = aws_sns_topic.email.arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = aws_iam_role.channel["email"].arn } }
      },
      {
        Sid       = "RefuseOtherSubscriptionProtocols"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Subscribe"
        Resource  = aws_sns_topic.email.arn
        Condition = { StringNotEquals = { "sns:Protocol" = "email" } }
      },
      {
        Sid       = "RefuseOtherSubscriptionEndpoints"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Subscribe"
        Resource  = aws_sns_topic.email.arn
        Condition = { StringNotEquals = { "sns:Endpoint" = var.email_endpoint } }
      },
    ]
  })
}

resource "aws_sns_topic_subscription" "owner_email" {
  topic_arn  = aws_sns_topic.email.arn
  protocol   = "email"
  endpoint   = var.email_endpoint
  depends_on = [aws_sns_topic_policy.email]
}

resource "aws_cloudwatch_log_group" "channel" {
  for_each          = local.channels
  name              = "/aws/lambda/family-alerts-${each.key}"
  retention_in_days = 30
}

resource "aws_iam_role" "channel" {
  for_each = local.channels
  name     = "family-alerts-${each.key}"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  lifecycle {
    precondition {
      condition = each.key != "telegram" || can(regex(
        "^arn:aws:secretsmanager:${var.region}:${var.account_id}:secret:[A-Za-z0-9/_+=.@-]+-[A-Za-z0-9]{6}$",
        var.telegram_secret_arn
      ))
      error_message = "The owner-provisioned Telegram secret must be an exact ARN in this account and Region."
    }
  }
}

resource "aws_iam_role_policy" "channel" {
  for_each = local.channels
  name     = "family-alert-delivery"
  role     = aws_iam_role.channel[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.channel[each.key].arn}:*"
      },
      {
        Effect   = "Allow"
        Action   = each.key == "email" ? "sns:Publish" : "secretsmanager:GetSecretValue"
        Resource = each.key == "email" ? aws_sns_topic.email.arn : var.telegram_secret_arn
      },
    ]
  })
}

data "archive_file" "delivery" {
  type        = "zip"
  output_path = "${path.root}/.terraform/family-alerts-delivery-${var.account_id}.zip" # one a caller: they are written side by side
  source {
    filename = "delivery.py"
    content  = file("${path.module}/delivery.py")
  }
}

resource "aws_lambda_function" "channel" {
  for_each         = local.channels
  function_name    = aws_iam_role.channel[each.key].name
  role             = aws_iam_role.channel[each.key].arn
  handler          = "delivery.handler"
  runtime          = "python3.13"
  architectures    = ["arm64"]
  timeout          = 30
  memory_size      = 128
  filename         = data.archive_file.delivery.output_path
  source_code_hash = data.archive_file.delivery.output_base64sha256

  environment {
    variables = merge(
      {
        CHANNEL          = each.key
        INPUT_TOPICS     = jsonencode([for topic in each.value : aws_sns_topic.raw[topic].arn])
        ALARM_ARN_PREFIX = local.alarm_prefix
        ACCOUNT_NAME     = var.account_name
      },
      each.key == "email" ? { EMAIL_TOPIC_ARN = aws_sns_topic.email.arn } : { TELEGRAM_SECRET_ARN = var.telegram_secret_arn },
      each.key == "telegram" && local.restores_topic_arn != null ? { RESTORES_TOPIC = local.restores_topic_arn } : {},
    )
  }

  depends_on = [aws_iam_role_policy.channel]
}

resource "aws_lambda_function_event_invoke_config" "channel" {
  for_each                     = local.channels
  function_name                = aws_lambda_function.channel[each.key].function_name
  maximum_event_age_in_seconds = 3600
  maximum_retry_attempts       = 2
}

resource "aws_lambda_permission" "topic" {
  for_each       = local.subscriptions
  statement_id   = "AllowSNS-${each.value.topic}"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.channel[each.value.channel].function_name
  principal      = "sns.amazonaws.com"
  source_arn     = aws_sns_topic.raw[each.value.topic].arn
  source_account = var.account_id
}

resource "aws_sns_topic_subscription" "channel" {
  for_each  = local.subscriptions
  topic_arn = aws_sns_topic.raw[each.value.topic].arn
  protocol  = "lambda"
  endpoint  = aws_lambda_function.channel[each.value.channel].arn
  depends_on = [
    aws_sns_topic_policy.raw,
    aws_lambda_permission.topic,
    aws_lambda_function_event_invoke_config.channel,
  ]
}

resource "aws_lambda_permission" "restores" {
  count          = var.restores_topic == null ? 0 : 1
  statement_id   = "AllowSNS-restores"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.channel["telegram"].function_name
  principal      = "sns.amazonaws.com"
  source_arn     = local.restores_topic_arn
  source_account = var.account_id
}

resource "aws_sns_topic_subscription" "restores" {
  count      = var.restores_topic == null ? 0 : 1
  topic_arn  = local.restores_topic_arn
  protocol   = "lambda"
  endpoint   = aws_lambda_function.channel["telegram"].arn
  depends_on = [aws_lambda_permission.restores, aws_lambda_function_event_invoke_config.channel]
}

locals {
  delivery_alarms = {
    telegram-errors = {
      metric     = "Errors"
      namespace  = "AWS/Lambda"
      dimensions = { FunctionName = aws_lambda_function.channel["telegram"].function_name }
      threshold  = 3
      period     = 900
      page       = true
    }
    telegram-dropped = {
      metric     = "AsyncEventsDropped"
      namespace  = "AWS/Lambda"
      dimensions = { FunctionName = aws_lambda_function.channel["telegram"].function_name }
      threshold  = 1
      period     = 300
      page       = true
    }
    ingress-notifications-failed = {
      metric     = "NumberOfNotificationsFailed"
      namespace  = "AWS/SNS"
      dimensions = { TopicName = aws_sns_topic.raw["ingress"].name }
      threshold  = 1
      period     = 300
      page       = true
    }
    email-errors = {
      metric     = "Errors"
      namespace  = "AWS/Lambda"
      dimensions = { FunctionName = aws_lambda_function.channel["email"].function_name }
      threshold  = 3
      period     = 900
      page       = false
    }
    email-dropped = {
      metric     = "AsyncEventsDropped"
      namespace  = "AWS/Lambda"
      dimensions = { FunctionName = aws_lambda_function.channel["email"].function_name }
      threshold  = 1
      period     = 300
      page       = false
    }
    email-notifications-failed = {
      metric     = "NumberOfNotificationsFailed"
      namespace  = "AWS/SNS"
      dimensions = { TopicName = aws_sns_topic.email.name }
      threshold  = 1
      period     = 300
      page       = false
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "delivery" {
  for_each            = local.delivery_alarms
  alarm_name          = "family-alerts-${each.key}"
  alarm_description   = "Family operational notification delivery requires investigation."
  namespace           = each.value.namespace
  metric_name         = each.value.metric
  dimensions          = each.value.dimensions
  statistic           = "Sum"
  period              = each.value.period
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = each.value.threshold
  treat_missing_data  = "notBreaching"
  # Telegram and ingress failures use the independent sanitizer. Email failures
  # stay visible in CloudWatch without reinvoking either notification path.
  alarm_actions = each.value.page ? [aws_sns_topic.raw["health"].arn] : []
}

output "ingress_topic_arn" {
  description = "The regional family-alerts CloudWatch action topic."
  value       = aws_sns_topic.raw["ingress"].arn
}
