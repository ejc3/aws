# lights-receipts-prod.tf
#
# Receipts by email for Lights PRODUCTION (lights-prod.tf): lights-receipts.tf again with production's own of everything
# that holds or moves a person's mail. Read that file's header first; what it says of the design holds here.
#
#   lights-receipts+<token> at local.lights_prod_receipts_domain (dolphin-labs.dev today)
#
#   Cloudflare Email Routing   a second literal rule, local part `lights-receipts`, priority 40, to the Worker
#                              lights-prod. Staging's `receipts` rule and address are untouched (testers use them). The
#                              zone's subaddressing, turned on and watched by lights-receipts.tf, covers this rule too.
#   lights-prod email()        keeps the raw MIME in lights-receipts-prod (lights-prod.tf makes it; bound as RECEIPTS in
#                              env.production) and calls:
#   lights-receipts-prod       its own function, role, log group, function URL and alarms, shaped as staging's, signed
#                              with production's own key (lights-vision-worker-prod), which may invoke nothing else of
#                              the two. Staging's key cannot invoke it.
#
# WHY A SECOND FILE AND NOT for_each OVER BOTH SITES. One definition would change the address of every staging resource
# (lights_receipts becomes lights_receipts["stage"]), which needs moved blocks. So the blocks are written twice, and
# scripts/test-lights-receipts-prod.py fails when a production block stops matching staging's apart from the names. The
# stand-in code is staging's archive, the same file.
#
# TWO SWITCHES, as lights-mcp-stage.tf has, so that nothing rests on remembering when not to run the loader (production's
# is run for other things too, and loads the whole container):
#   1. local.lights_prod_receipts_enabled, on: the function, its role, logs, URL and alarms, the key's grant, and the
#      deploy's grant and variable. No mail rule and no setting: nothing can reach the function, and Cloudflare refuses
#      lights-receipts+<token> as it does any unknown address.
#   2. local.lights_prod_receipts_routed, off until the function has its real code: the mail rule, and the four settings
#      in production's container. The output's precondition refuses a plan with this one on and the first off.
#
# ORDER:
#   1. Apply. Each of the two new alarms sends one OK mail when first evaluated.
#   2. LIGHTS_RECEIPTS_FUNCTION_PROD now exists: start dolphin-labs' lights-receipts.yml by hand, once
#      (`gh workflow run lights-receipts.yml --ref main` there; no run of its own would find anything new). The workflow
#      has to know the variable (its branch lights-receipts-prod-deploy): it then fails unless each function reports the
#      CodeSha256 of the bundle it sent, so a run that passes and names lights-receipts-prod has put the code there.
#   3. A one-line pull request sets local.lights_prod_receipts_routed = true. Apply. The mail rule's precondition refuses
#      this while the function still reports the stand-in's hash (it compares with the stand-in as it is in the
#      repository, which is why that file must not change; it cannot tell a good bundle from a bad one). Until step 4's
#      loader, lights-prod has no settings and refuses the address's mail ("Receipts by email is not set up here.").
#   4. After a lights-prod deploy has finished (env.production already binds RECEIPTS):
#      scripts/workers-prod-secrets.sh lights. Then take an address in the app and mail a real receipt to it: its items
#      showing in the inbox is the proof.
# With the settings loaded and the stand-in still answering, mail would be accepted (no bounce), show nothing while the
# Worker tries three times about a minute apart, then stand in the inbox as "Couldn't read this email." It is not read
# again once the real code lands, and forwarding the same email again is accepted and ignored: delete it in the app
# first, then forward it.
#
# TAKING IT OUT. Set _routed false: the rule and the settings go. `wrangler secret bulk` never deletes, so also delete
# LIGHTS_RECEIPTS_URL, _REGION, _DOMAIN and _LOCAL_PART from lights-prod, or the app keeps showing an address whose mail
# Cloudflare refuses. Then _enabled false removes the rest. The bucket and its 90-day rule stay, as they hold mail.
#
# SPEND. As staging's, per site: at the Worker's 200 parses an hour, under $0.25 an hour.
locals {
  # The two switches, above.
  lights_prod_receipts_enabled = true
  lights_prod_receipts_routed  = false

  # The rule also needs the zone, and the Worker it sends to (lights-prod.tf's ORDER, step 2).
  lights_prod_receipts_route = local.lights_prod_receipts_enabled && local.lights_prod_receipts_routed && local.dolphin_enabled && local.lights_prod_domain

  # Production's own address. The domain is its own local, so moving staging's does not move this one.
  lights_prod_receipts_domain     = local.dolphin_labs_domain
  lights_prod_receipts_local_part = "lights-receipts"
  lights_prod_receipts_function   = "lights-receipts-prod"

  # What lights-prod reads (constellation worker/receipts.ts); lights-prod.tf merges it into production's container.
  lights_prod_receipts_env = local.lights_prod_receipts_route ? {
    LIGHTS_RECEIPTS_URL        = aws_lambda_function_url.lights_receipts_prod[0].function_url
    LIGHTS_RECEIPTS_REGION     = var.aws_region
    LIGHTS_RECEIPTS_DOMAIN     = local.lights_prod_receipts_domain
    LIGHTS_RECEIPTS_LOCAL_PART = local.lights_prod_receipts_local_part
  } : {}
}

resource "cloudflare_email_routing_rule" "lights_receipts_prod" {
  count    = local.lights_prod_receipts_route ? 1 : 0
  zone_id  = var.dolphin_zone_id
  name     = "Lights production receipts by email"
  enabled  = true
  priority = 40
  matchers = [{ type = "literal", field = "to", value = "${local.lights_prod_receipts_local_part}@${local.lights_prod_receipts_domain}" }]
  actions  = [{ type = "worker", value = [local.lights_prod_worker] }]

  depends_on = [cloudflare_email_routing_dns.dolphin, terraform_data.lights_receipts_subaddressing]

  # Never to the stand-in: code_sha256 is what Lambda reports the function holds, read at each plan.
  lifecycle {
    precondition {
      condition     = aws_lambda_function.lights_receipts_prod[0].code_sha256 != data.archive_file.lights_receipts_placeholder.output_base64sha256
      error_message = "lights-receipts-prod still holds Terraform's stand-in code. Deploy the parser (dolphin-labs' lights-receipts.yml, run by hand) before lights_prod_receipts_routed."
    }
  }
}

# The raw-mail bucket is lights-prod.tf's (private, no r2.dev domain, prevent_destroy). Staging's backstop, on it. Not
# behind the switches: mail already kept there still has to go.
resource "cloudflare_r2_bucket_lifecycle" "lights_receipts_prod" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_prod["lights-receipts-prod"].name
  rules = [
    {
      id         = "raw-mail-expires-after-90-days"
      enabled    = true
      conditions = { prefix = "" }
      delete_objects_transition = {
        condition = { type = "Age", max_age = 90 * 24 * 3600 }
      }
      abort_multipart_uploads_transition = {
        condition = { type = "Age", max_age = 7 * 24 * 3600 }
      }
    },
  ]
}

# -------------------------------------------------------------------------------------
# The parser Lambda
# -------------------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "lights_receipts_prod" {
  count             = local.lights_prod_receipts_enabled ? 1 : 0
  name              = "/aws/lambda/${local.lights_prod_receipts_function}"
  retention_in_days = 30
}

resource "aws_iam_role" "lights_receipts_prod" {
  count = local.lights_prod_receipts_enabled ? 1 : 0
  name  = local.lights_prod_receipts_function
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = local.lights_prod_receipts_function, Project = "constellation-lights" }
}

resource "aws_iam_role_policy" "lights_receipts_prod" {
  count = local.lights_prod_receipts_enabled ? 1 : 0
  name  = "parse-receipts"
  role  = aws_iam_role.lights_receipts_prod[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "InvokeClaudeHaiku55"
        Effect = "Allow"
        Action = "bedrock:InvokeModel"
        Resource = [
          "arn:aws:bedrock:*:${data.aws_caller_identity.current.account_id}:inference-profile/${local.bedrock_haiku_profile}",
          "arn:aws:bedrock:*::foundation-model/${local.bedrock_haiku_model}",
        ]
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.lights_receipts_prod[0].arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "lights_receipts_prod" {
  count         = local.lights_prod_receipts_enabled ? 1 : 0
  function_name = local.lights_prod_receipts_function
  description   = "Lights receipts by email, production: reads one forwarded receipt (HTML or PDF) with Claude Haiku 5.5 and returns its line items; stores nothing"
  role          = aws_iam_role.lights_receipts_prod[0].arn
  # constellation's bundle exports index.handler too, so the deploy role needs no UpdateFunctionConfiguration.
  handler                        = "index.handler"
  runtime                        = "nodejs22.x"
  architectures                  = ["arm64"]
  memory_size                    = 1024
  timeout                        = 60
  reserved_concurrent_executions = 5
  filename                       = data.archive_file.lights_receipts_placeholder.output_path

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lights_receipts_prod[0].name
  }

  environment {
    variables = {
      BEDROCK_REGION = local.bedrock_haiku_region
      BEDROCK_MODEL  = local.bedrock_haiku_profile
    }
  }

  tags = { Name = local.lights_prod_receipts_function, Project = "constellation-lights" }

  # lights-receipts.yml owns the code; Terraform owns everything else, the handler included.
  lifecycle {
    ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]
  }

  depends_on = [aws_iam_role_policy.lights_receipts_prod]
}

resource "aws_lambda_function_url" "lights_receipts_prod" {
  count              = local.lights_prod_receipts_enabled ? 1 : 0
  function_name      = aws_lambda_function.lights_receipts_prod[0].function_name
  authorization_type = "AWS_IAM"
}

# Production's key may call this function, through its URL only.
resource "aws_iam_user_policy" "lights_vision_worker_prod_receipts" {
  count = local.lights_prod_receipts_enabled ? 1 : 0
  name  = "invoke-receipts-parser"
  user  = aws_iam_user.lights_vision_worker_prod.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "InvokeTheReceiptParserUrl"
        Effect    = "Allow"
        Action    = "lambda:InvokeFunctionUrl"
        Resource  = aws_lambda_function.lights_receipts_prod[0].arn
        Condition = { StringEquals = { "lambda:FunctionUrlAuthType" = "AWS_IAM" } }
      },
      {
        Sid       = "InvokeTheReceiptParserOnlyThroughItsUrl"
        Effect    = "Allow"
        Action    = "lambda:InvokeFunction"
        Resource  = aws_lambda_function.lights_receipts_prod[0].arn
        Condition = { Bool = { "lambda:InvokedViaFunctionUrl" = "true" } }
      },
    ]
  })
}

resource "aws_cloudwatch_metric_alarm" "lights_receipts_prod_invocations" {
  count               = local.lights_prod_receipts_enabled ? 1 : 0
  alarm_name          = "lights-receipts-prod-invocations"
  alarm_description   = "lights-receipts-prod ran more than 200 times in an hour, the Lights Worker's own hourly limit: each run is about $0.0009 of Claude Haiku 5.5. See /aws/lambda/lights-receipts-prod and the lights-prod Worker's logs."
  namespace           = "AWS/Lambda"
  metric_name         = "Invocations"
  dimensions          = { FunctionName = aws_lambda_function.lights_receipts_prod[0].function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 200
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "lights_receipts_prod_errors" {
  count               = local.lights_prod_receipts_enabled ? 1 : 0
  alarm_name          = "lights-receipts-prod-errors"
  alarm_description   = "lights-receipts-prod failed more than 5 times in an hour: receipts by email are not being read. See /aws/lambda/lights-receipts-prod."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.lights_receipts_prod[0].function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 5
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

output "lights_receipts_prod" {
  description = "Lights production receipts by email: the parser function, its URL, the raw-mail bucket, and the address (<local_part>+<token>@<domain>), which takes mail only when routed. Null when not enabled."
  value = local.lights_prod_receipts_enabled ? {
    routed     = local.lights_prod_receipts_route
    function   = aws_lambda_function.lights_receipts_prod[0].function_name
    url        = aws_lambda_function_url.lights_receipts_prod[0].function_url
    region     = var.aws_region
    bucket     = cloudflare_r2_bucket.lights_prod["lights-receipts-prod"].name
    domain     = local.lights_prod_receipts_domain
    local_part = local.lights_prod_receipts_local_part
  } : null

  # An output is evaluated on every plan, so this holds whatever the switches are.
  precondition {
    condition     = local.lights_prod_receipts_enabled || !local.lights_prod_receipts_routed
    error_message = "lights_prod_receipts_routed needs lights_prod_receipts_enabled: the mail rule and the settings would point at a parser that does not exist."
  }
}
