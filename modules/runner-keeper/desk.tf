# The desk (runner-app/keeper_desk.py): gives a keeper one registration at a time, and looks at the keepers from outside.

resource "aws_cloudwatch_log_group" "desk" {
  name              = "/aws/lambda/${local.name}-desk"
  retention_in_days = 30
}

resource "aws_iam_role" "desk" {
  name        = "${local.name}-desk"
  description = "The desk of dolphin-labs' virtual runners: one registration at a time, and the watch over the keepers' table"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
  tags = { Name = "${local.name}-desk", Project = "dolphin-labs" }
}

resource "aws_iam_role_policy" "desk" {
  name = "register-and-watch"
  role = aws_iam_role.desk.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OwnLog"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.desk.arn}:log-stream:*"
      },
      { Sid = "RunnersApp", Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = var.app_secret.arn },
      {
        # Never what is sealed: a read has to name its attributes, and only these.
        Sid      = "ReadTheTablesOpenPart"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:Scan"]
        Resource = aws_dynamodb_table.record.arn
        Condition = {
          "ForAllValues:StringEquals" = { "dynamodb:Attributes" = ["job", "epoch", "beat", "at", "state", "plain"] }
          Null                        = { "dynamodb:Attributes" = "false" }
          StringEqualsIfExists        = { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" }
        }
      },
      {
        Sid       = "ItsFigures"
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "RunnerKeeper" } }
      },
    ]
  })
}

resource "aws_lambda_function" "desk" {
  function_name    = "${local.name}-desk"
  description      = "Registrations for dolphin-labs' virtual runners, and the watch over their keepers"
  runtime          = "python3.12"
  handler          = "keeper_desk.handler"
  filename         = var.desk_zip.path
  source_code_hash = var.desk_zip.hash
  role             = aws_iam_role.desk.arn
  # A keeper waits 40 s for a registration.
  timeout     = 35
  memory_size = 256
  # A keeper asks for one at a time, and the watch runs beside it.
  reserved_concurrent_executions = 3

  environment {
    variables = merge(var.desk_env, {
      RUNNER_APP_SECRET = var.app_secret.name
      KEEPER_TABLE      = aws_dynamodb_table.record.name
      KEEPER_REGION     = local.home
    })
  }

  tags       = { Name = "${local.name}-desk", Project = "dolphin-labs" }
  depends_on = [aws_cloudwatch_log_group.desk, aws_iam_role_policy.desk]
}

# The watch's own name for the desk, so that AWS counts its rounds apart from the registrations that keepers ask for. A keeper may
# call only the other name.
resource "aws_lambda_alias" "watch" {
  count            = local.on
  name             = "watch"
  function_name    = aws_lambda_function.desk.function_name
  function_version = "$LATEST"
}

# A round that failed is not tried again: the next one comes within a minute.
resource "aws_lambda_function_event_invoke_config" "watch" {
  count                        = local.on
  function_name                = aws_lambda_function.desk.function_name
  qualifier                    = aws_lambda_alias.watch[0].name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 60
}

resource "aws_cloudwatch_event_rule" "watch" {
  count               = local.on
  name                = "${local.name}-watch"
  description         = "Look at the virtual runners' keepers from outside"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "watch" {
  count = local.on
  rule  = aws_cloudwatch_event_rule.watch[0].name
  arn   = aws_lambda_alias.watch[0].arn
  input = jsonencode({ watch = true })
}

resource "aws_lambda_permission" "watch" {
  count         = local.on
  statement_id  = "AllowWatch"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.desk.function_name
  qualifier     = aws_lambda_alias.watch[0].name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.watch[0].arn
}
