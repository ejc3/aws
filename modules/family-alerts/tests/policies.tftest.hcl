mock_provider "aws" {}
mock_provider "archive" {}

variables {
  account_id          = "111122223333"
  account_name        = "backup"
  region              = "us-west-1"
  email_endpoint      = "example-recipient@example.invalid"
  telegram_secret_arn = "arn:aws:secretsmanager:us-west-1:111122223333:secret:example-telegram-AbCd12"
}

override_resource {
  target = aws_sns_topic.raw["ingress"]
  values = { arn = "arn:aws:sns:us-west-1:111122223333:family-alerts" }
}

override_resource {
  target = aws_sns_topic.raw["health"]
  values = { arn = "arn:aws:sns:us-west-1:111122223333:family-alerts-delivery-health" }
}

override_resource {
  target = aws_sns_topic.email
  values = { arn = "arn:aws:sns:us-west-1:111122223333:family-alerts-email" }
}

override_resource {
  target = aws_iam_role.channel["email"]
  values = { arn = "arn:aws:iam::111122223333:role/example-alert-email" }
}

override_resource {
  target = aws_iam_role.channel["telegram"]
  values = { arn = "arn:aws:iam::111122223333:role/example-alert-telegram" }
}

run "the_owner_email_only_reads_sanitized_output_and_never_gets_the_bot_secret" {
  command = apply

  assert {
    condition = (
      aws_sns_topic_subscription.owner_email.topic_arn == aws_sns_topic.email.arn &&
      aws_sns_topic_subscription.owner_email.protocol == "email" &&
      toset(keys(aws_sns_topic_subscription.channel)) == toset(["email-ingress", "email-health", "telegram-ingress"])
    )
    error_message = "Email must receive only sanitized output, with a separate health path which cannot trigger Telegram."
  }

  assert {
    condition = (
      !strcontains(aws_iam_role_policy.channel["email"].policy, "secretsmanager:") &&
      strcontains(aws_iam_role_policy.channel["email"].policy, aws_sns_topic.email.arn) &&
      !strcontains(aws_iam_role_policy.channel["telegram"].policy, "sns:Publish") &&
      strcontains(aws_iam_role_policy.channel["telegram"].policy, var.telegram_secret_arn) &&
      !contains(keys(aws_lambda_function.channel["email"].environment[0].variables), "TELEGRAM_SECRET_ARN")
    )
    error_message = "The email and Telegram delivery roles must have disjoint delivery permissions."
  }

  assert {
    condition = one([
      for statement in jsondecode(aws_sns_topic_policy.email.policy).Statement : statement
      if statement.Sid == "RefusePublishOutsideTheSanitizer"
    ]).Condition.ArnNotEquals["aws:PrincipalArn"] == aws_iam_role.channel["email"].arn
    error_message = "The email-only topic must refuse publishes from outside the sanitizer."
  }

  assert {
    condition = alltrue([
      for topic in [
        { policy = aws_sns_topic_policy.raw["ingress"].policy, protocol = "lambda" },
        { policy = aws_sns_topic_policy.raw["health"].policy, protocol = "lambda" },
        { policy = aws_sns_topic_policy.email.policy, protocol = "email" },
        ] : anytrue([
          for statement in jsondecode(topic.policy).Statement :
          statement.Action == "sns:Subscribe" && statement.Effect == "Deny" &&
          try(statement.Condition.StringNotEquals["sns:Protocol"] == topic.protocol, false)
      ])
    ])
    error_message = "Raw topics may accept only Lambda subscriptions and sanitized output only email."
  }

  assert {
    condition = (
      try(toset(one([
        for statement in jsondecode(aws_sns_topic_policy.raw["ingress"].policy).Statement : statement
        if statement.Sid == "RefuseOtherSubscriptionEndpoints" && statement.Effect == "Deny"
        ]).Condition.StringNotEquals["sns:Endpoint"]) ==
      toset([aws_lambda_function.channel["telegram"].arn, aws_lambda_function.channel["email"].arn]), false) &&
      try(toset(one([
        for statement in jsondecode(aws_sns_topic_policy.raw["health"].policy).Statement : statement
        if statement.Sid == "RefuseOtherSubscriptionEndpoints" && statement.Effect == "Deny"
        ]).Condition.StringNotEquals["sns:Endpoint"]) ==
      toset([aws_lambda_function.channel["email"].arn]), false) &&
      try(one([
        for statement in jsondecode(aws_sns_topic_policy.email.policy).Statement : statement
        if statement.Sid == "RefuseOtherSubscriptionEndpoints" && statement.Effect == "Deny"
      ]).Condition.StringNotEquals["sns:Endpoint"] == var.email_endpoint, false)
    )
    error_message = "Only the exact sanitation endpoints and approved owner address may subscribe."
  }
}

run "ingress_is_regional_and_delivery_alarms_do_not_reinvoke_telegram" {
  command = apply

  assert {
    condition = (
      output.ingress_topic_arn == "arn:aws:sns:us-west-1:111122223333:family-alerts" &&
      jsondecode(aws_sns_topic_policy.raw["ingress"].policy).Statement[0].Condition.ArnLike["aws:SourceArn"] == "arn:aws:cloudwatch:us-west-1:111122223333:alarm:family-*" &&
      jsondecode(aws_sns_topic_policy.raw["ingress"].policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == var.account_id &&
      jsondecode(aws_sns_topic_policy.raw["ingress"].policy).Statement[1].Effect == "Deny" &&
      aws_lambda_permission.topic["telegram-ingress"].source_arn == output.ingress_topic_arn
    )
    error_message = "The ingress and invocation must be limited to the Family production account and Region."
  }

  assert {
    condition = (
      toset(aws_cloudwatch_metric_alarm.delivery["telegram-errors"].alarm_actions) == toset([aws_sns_topic.raw["health"].arn]) &&
      toset(aws_cloudwatch_metric_alarm.delivery["telegram-dropped"].alarm_actions) == toset([aws_sns_topic.raw["health"].arn]) &&
      aws_lambda_function_event_invoke_config.channel["telegram"].maximum_retry_attempts == 2 &&
      aws_lambda_function_event_invoke_config.channel["telegram"].maximum_event_age_in_seconds == 3600 &&
      length(aws_cloudwatch_metric_alarm.delivery["email-errors"].alarm_actions) == 0
    )
    error_message = "Telegram failures must page via email, with bounded retry and no feedback loop."
  }
}

run "a_telegram_secret_from_another_account_is_refused" {
  command = plan
  variables {
    telegram_secret_arn = "arn:aws:secretsmanager:us-west-1:444455556666:secret:example-telegram-AbCd12"
  }
  expect_failures = [aws_iam_role.channel["telegram"]]
}

run "a_restores_messages_go_to_telegram_alone_once_their_topic_is_named" {
  command = plan
  variables { restores_topic = "family-stage-restore-uses" }
  assert {
    condition = (
      aws_sns_topic_subscription.restores[0].topic_arn == "arn:aws:sns:us-west-1:111122223333:family-stage-restore-uses" && aws_sns_topic_subscription.restores[0].protocol == "lambda" &&
      aws_lambda_permission.restores[0].source_arn == aws_sns_topic_subscription.restores[0].topic_arn &&
      aws_lambda_function.channel["telegram"].environment[0].variables.RESTORES_TOPIC == aws_sns_topic_subscription.restores[0].topic_arn &&
      !contains(keys(aws_lambda_function.channel["email"].environment[0].variables), "RESTORES_TOPIC")
    )
    error_message = "The codes of approvals go to the owner's phone, and not through the sanitized email as well."
  }
}

run "without_one_nothing_is_added" {
  command = plan
  assert {
    condition     = length(aws_sns_topic_subscription.restores) == 0 && !contains(keys(aws_lambda_function.channel["telegram"].environment[0].variables), "RESTORES_TOPIC")
    error_message = "No topic, no subscription."
  }
}

run "another_topic_is_refused" {
  command = plan
  variables { restores_topic = "family-alerts" }
  expect_failures = [var.restores_topic]
}
