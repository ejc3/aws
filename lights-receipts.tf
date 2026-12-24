# lights-receipts.tf
#
# Receipts by email for the Lights app (constellation docs/LIGHTS.md, "Receipts by email"): a person forwards a store's
# receipt to their own address and the app learns what they bought. Each Lights account gets one unguessable address,
#
#   receipts+<token> at local.lights_receipts_domain (dolphin-labs.dev today)
#
# and mail for it goes:
#
#   Cloudflare Email Routing   one literal rule for the local part `receipts` on dolphin-labs.dev, action: the Worker
#                              lights-stage. Subaddressing is on for the zone, so `receipts+<token>` matches the rule
#                              (RFC 5233 plus addressing; Cloudflare keeps the +detail in what the Worker sees).
#   lights-stage email()       ejc3/constellation apps/lights-web. It rejects at SMTP a missing or unknown token (the
#                              sender gets a bounce), checks the account's limits, puts the raw MIME into the R2 bucket
#                              lights-receipts (bound as RECEIPTS in its wrangler config: no R2 token here), and calls:
#   lights-receipts-stage      this Lambda, through its function URL with AWS_IAM auth, SigV4-signed with the Worker's
#                              existing key (lights-vision.tf, user lights-vision-worker-stage). Code: ejc3/constellation
#                              apps/lights-receipts. It extracts the text of the HTML or PDF, asks Claude Haiku 5.5 on
#                              Bedrock for the line items against a strict JSON schema, and returns them. It stores
#                              nothing and logs only ids, sizes, timings and outcomes.
#
# This file is STAGING's. Production's own parser, address and settings are lights-receipts-prod.tf's.
#
# WHY NOT A SUBDOMAIN AND A CATCH-ALL. Cloudflare's Email Routing docs (developers.cloudflare.com/email-routing/setup/
# subdomains/, checked 2026-11-30): "Catch-all rules are only available for the apex domain". A subdomain such as
# receipts.dolphin-labs.dev takes literal rules only, and is added in the dashboard (no documented API). A catch-all on
# the apex would hand every unknown address on dolphin-labs.dev to one app. One literal rule plus subaddressing
# keeps the rest of the domain as it is: unknown addresses are still refused by Cloudflare. The rule has priority 30,
# after the privacy (10) and work-address (20) rules of dolphin-labs-email.tf, which match other local parts anyway.
#
# THE ADDRESS IS CONFIG, NOT CODE. The domain and the local part (the address is <local>+<token>@<domain>) are
# locals here and go into the Worker's container (workers-stage/lights/terraform, lights-vision.tf) as
# LIGHTS_RECEIPTS_DOMAIN and LIGHTS_RECEIPTS_LOCAL_PART; the Worker never hardcodes them. The owner
# may move the address to Lights' own production domain later: change local.lights_receipts_domain (and the zone).
#
# SUBADDRESSING is a zone setting, support_subaddress, set by PATCH /zones/{zone_id}/email/routing (Cloudflare API
# reference, "Update Email Routing settings", Zone Settings Write). Upstream terraform-provider-cloudflare has it as
# cloudflare_email_routing_settings.support_subaddress; the pinned fork (ejc3/cloudflare 5.25.0, main.tf) does not yet.
# Until it does, terraform_data.lights_receipts_subaddressing makes that one call at apply with Terraform's own
# Cloudflare token (read from Secrets Manager onto stdin, never a command line) and reads the setting back. When the
# fork carries the argument, replace it with cloudflare_email_routing_settings (import by zone id). The setting is
# zone-wide: ej+anything also reaches ej's rule, which changes nothing for the existing addresses. Nothing turns it off
# again on destroy. If someone switches it off in the dashboard, Terraform will not notice: taint the resource to put it back.
#
# THE RAW-MAIL BUCKET holds in-flight mail only: the Worker deletes each message once handled; an unreadable one stays
# until the person dismisses it in the app. That retention is stated in constellation docs/LIGHTS.md ("Receipts by
# email"). As a backstop, a lifecycle rule deletes any object 90 days old, so raw personal mail is never kept forever: a
# message nobody dismissed goes then too. A managed lifecycle replaces R2's default rule (dolphin-labs-live-logs.tf), so
# it keeps that one as well (abort incomplete multipart uploads after 7 days). No versioning, no archive. Private, no
# r2.dev domain, prevent_destroy.
#
# THE LAMBDA runs in var.aws_region, as the other functions here; its code calls Bedrock in local.bedrock_haiku_region
# itself (BEDROCK_REGION, BEDROCK_MODEL). arm64, Node 22, 1024 MB (pdf.js), 60 s, at most 5 at once. Its role can call
# only bedrock:InvokeModel (no stream, no Marketplace: the account is already subscribed) on the Haiku 5.5 US inference
# profile and the foundation model in each region the profile routes to (bedrock-haiku.tf explains the wildcard), and
# write its own log group (30 days). Terraform creates it with a stand-in (lights-receipts/index.mjs) and then leaves
# the code to constellation's deploy, as dolphin-maps-loop.tf does.
#
# WHO REACHES WHAT
#   lights-vision-worker-stage   lambda:InvokeFunctionUrl on this one function when its URL's auth type is AWS_IAM, and
#   (the Worker's key)           lambda:InvokeFunction on it only when invoked through the function URL. AWS requires
#                                both for function URLs created since October 2025 (docs.aws.amazon.com/lambda/latest/dg/
#                                urls-auth.html: "new function URLs will require both lambda:InvokeFunctionUrl and
#                                lambda:InvokeFunction permissions"); lambda:InvokedViaFunctionUrl is a condition key of
#                                InvokeFunction (Service Authorization Reference, AWS Lambda). Same account, so an
#                                identity policy is enough and the function has no resource policy.
#   lights-receipts-deploy       GitHub OIDC from ejc3/constellation .github/workflows/lights-receipts.yml on main, in the
#                                main-only environment lights-receipts: UpdateFunctionCode (a zip, no S3), GetFunction and
#                                GetFunctionConfiguration on this function. No UpdateFunctionConfiguration: the handler,
#                                environment and role stay Terraform's. The role ARN, function name and region are
#                                environment variables of lights-receipts (LIGHTS_RECEIPTS_DEPLOY_ROLE_ARN,
#                                LIGHTS_RECEIPTS_FUNCTION, LIGHTS_RECEIPTS_REGION).
#
# SPEND. Haiku 5.5 list price is $0.10 per million input tokens and $0.50 per million output. One email is about 6,000
# input and 600 output tokens: $0.0006 + $0.0003, about $0.0009. The Worker's own limit (LIMITS.spendAlarmPerHour in
# constellation) is 200 parses an hour, under $0.20 an hour of Bedrock; the Lambda's own time at that rate (1 GB, ~10 s
# each) is about $0.03 an hour. The alarms below mail cost-alerts at more than 200 invocations in an hour and at more than
# 5 errors in an hour; reserved concurrency 5 caps the burst.
locals {
  lights_receipts_domain     = local.dolphin_labs_domain
  lights_receipts_local_part = "receipts"
  # Only the zone's own resources gate it, not people/addresses: the rule sends mail to a Worker, not to a person.
  lights_receipts_enabled = local.dolphin_enabled
  lights_receipts = {
    function    = "lights-receipts-stage"
    bucket      = "lights-receipts"
    deploy      = "lights-receipts-deploy"
    environment = "lights-receipts"
    workflow    = "ejc3/constellation/.github/workflows/lights-receipts.yml@refs/heads/main"
  }
}

# -------------------------------------------------------------------------------------
# Email Routing on dolphin-labs.dev
# -------------------------------------------------------------------------------------

# An exception the owner approved (2026-11-30, ejc3/aws#1179): AGENTS.md otherwise forbids local-exec for Cloudflare
# (#16). The pinned provider fork (5.25.0) has no support_subaddress attribute on cloudflare_email_routing_settings, not
# even a computed one, and receipts+<token> addresses need it. So this one call sets it, and every plan reads it back
# (data "external" below, read-only) and warns through a check block if it is ever switched off: re-arm it with
#   terraform apply -replace='terraform_data.lights_receipts_subaddressing[0]'
# When the provider gains the attribute, replace this with the typed resource and drop the exception.
resource "terraform_data" "lights_receipts_subaddressing" {
  count = local.lights_receipts_enabled ? 1 : 0

  triggers_replace = {
    zone               = var.dolphin_zone_id
    support_subaddress = true
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    environment = { ZONE_ID = var.dolphin_zone_id }
    command     = <<-EOT
      set -euo pipefail
      aws secretsmanager get-secret-value --region ${var.aws_region} --secret-id ${data.aws_secretsmanager_secret_version.cloudflare_token.secret_id} --query SecretString --output text | python3 -I -c '
      import json, os, sys, urllib.request
      token = sys.stdin.read().strip()
      url = "https://api.cloudflare.com/client/v4/zones/" + os.environ["ZONE_ID"] + "/email/routing"
      def call(method, body=None):
          data = None if body is None else json.dumps(body).encode()
          req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
          with urllib.request.urlopen(req, timeout=30) as r:
              return json.load(r)
      call("PATCH", {"support_subaddress": True})
      if call("GET")["result"].get("support_subaddress") is not True:
          sys.exit("Email Routing support_subaddress is still off after the PATCH (lights-receipts.tf)")
      print("Email Routing subaddressing is on")
      '
    EOT
  }

  depends_on = [cloudflare_email_routing_dns.dolphin]
}

# The drift read: read-only, every plan (after the call above when it runs in the same apply).
data "external" "lights_receipts_subaddressing" {
  count   = local.lights_receipts_enabled ? 1 : 0
  program = ["python3", "-I", "${path.module}/scripts/cf-email-subaddressing.py"]
  query = {
    zone_id   = var.dolphin_zone_id
    secret_id = data.aws_secretsmanager_secret_version.cloudflare_token.secret_id
    region    = var.aws_region
  }

  depends_on = [terraform_data.lights_receipts_subaddressing]
}

check "lights_receipts_subaddressing_on" {
  assert {
    condition = !local.lights_receipts_enabled || contains(
      ["true", "unreachable"], # unreachable = a network blip, not a real regression
      data.external.lights_receipts_subaddressing[0].result.support_subaddress
    )
    error_message = "Email Routing subaddressing is OFF on dolphin-labs.dev, so every receipts+<token> message bounces. Re-arm it: terraform apply -replace='terraform_data.lights_receipts_subaddressing[0]' (lights-receipts.tf)."
  }
}

resource "cloudflare_email_routing_rule" "lights_receipts" {
  count    = local.lights_receipts_enabled ? 1 : 0
  zone_id  = var.dolphin_zone_id
  name     = "Lights receipts by email"
  enabled  = true
  priority = 30
  matchers = [{ type = "literal", field = "to", value = "${local.lights_receipts_local_part}@${local.lights_receipts_domain}" }]
  actions  = [{ type = "worker", value = [local.lights_vision_worker.worker] }]

  depends_on = [cloudflare_email_routing_dns.dolphin, terraform_data.lights_receipts_subaddressing]
}

# -------------------------------------------------------------------------------------
# The raw-mail bucket (in-flight only; the Worker binds it as RECEIPTS)
# -------------------------------------------------------------------------------------

resource "cloudflare_r2_bucket" "lights_receipts" {
  account_id    = var.cloudflare_account_id
  name          = local.lights_receipts.bucket
  location      = "wnam"
  storage_class = "Standard"

  # It can hold mail a person has not dismissed yet; never destroyed by a plan.
  lifecycle {
    prevent_destroy = true
  }
}

# A backstop, not the normal path: the Worker deletes each message once handled. One it never handles (a failure
# between its put and its delete, an abandoned account) still goes after 90 days, so raw personal mail is never
# kept forever (ejc3/aws#1179 review). R2's default abort-multipart rule is kept, as a managed lifecycle replaces it.
resource "cloudflare_r2_bucket_lifecycle" "lights_receipts" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_receipts.name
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

resource "cloudflare_r2_managed_domain" "lights_receipts" {
  account_id  = var.cloudflare_account_id
  bucket_name = cloudflare_r2_bucket.lights_receipts.name
  enabled     = false
}

# -------------------------------------------------------------------------------------
# The parser Lambda
# -------------------------------------------------------------------------------------

data "archive_file" "lights_receipts_placeholder" {
  type             = "zip"
  output_file_mode = "0664"
  source_file      = "${path.module}/lights-receipts/index.mjs"
  output_path      = "${path.module}/.terraform/lights-receipts-placeholder.zip"
}

resource "aws_cloudwatch_log_group" "lights_receipts" {
  name              = "/aws/lambda/${local.lights_receipts.function}"
  retention_in_days = 30
}

resource "aws_iam_role" "lights_receipts" {
  name = local.lights_receipts.function
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Name = local.lights_receipts.function, Project = "constellation-lights" }
}

resource "aws_iam_role_policy" "lights_receipts" {
  name = "parse-receipts"
  role = aws_iam_role.lights_receipts.id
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
        Resource = "${aws_cloudwatch_log_group.lights_receipts.arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "lights_receipts" {
  function_name = local.lights_receipts.function
  description   = "Lights receipts by email: reads one forwarded receipt (HTML or PDF) with Claude Haiku 5.5 and returns its line items; stores nothing"
  role          = aws_iam_role.lights_receipts.arn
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
    log_group  = aws_cloudwatch_log_group.lights_receipts.name
  }

  environment {
    variables = {
      BEDROCK_REGION = local.bedrock_haiku_region
      BEDROCK_MODEL  = local.bedrock_haiku_profile
    }
  }

  tags = { Name = local.lights_receipts.function, Project = "constellation-lights" }

  # lights-receipts.yml owns the code; Terraform owns everything else, the handler included.
  lifecycle {
    ignore_changes = [filename, source_code_hash, s3_bucket, s3_key, s3_object_version]
  }

  depends_on = [aws_iam_role_policy.lights_receipts]
}

resource "aws_lambda_function_url" "lights_receipts" {
  function_name      = aws_lambda_function.lights_receipts.function_name
  authorization_type = "AWS_IAM"
}

# The Worker's key may call this function, through its URL only.
resource "aws_iam_user_policy" "lights_vision_worker_receipts" {
  name = "invoke-receipts-parser"
  user = aws_iam_user.lights_vision_worker.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "InvokeTheReceiptParserUrl"
        Effect    = "Allow"
        Action    = "lambda:InvokeFunctionUrl"
        Resource  = aws_lambda_function.lights_receipts.arn
        Condition = { StringEquals = { "lambda:FunctionUrlAuthType" = "AWS_IAM" } }
      },
      {
        Sid       = "InvokeTheReceiptParserOnlyThroughItsUrl"
        Effect    = "Allow"
        Action    = "lambda:InvokeFunction"
        Resource  = aws_lambda_function.lights_receipts.arn
        Condition = { Bool = { "lambda:InvokedViaFunctionUrl" = "true" } }
      },
    ]
  })
}

# Spend: more than the Worker's 200 parses an hour (LIMITS.spendAlarmPerHour) means its limit is not holding.
resource "aws_cloudwatch_metric_alarm" "lights_receipts_invocations" {
  alarm_name          = "lights-receipts-invocations"
  alarm_description   = "lights-receipts-stage ran more than 200 times in an hour, the Lights Worker's own hourly limit: each run is about $0.0009 of Claude Haiku 5.5. See /aws/lambda/lights-receipts-stage and the lights-stage Worker's logs."
  namespace           = "AWS/Lambda"
  metric_name         = "Invocations"
  dimensions          = { FunctionName = aws_lambda_function.lights_receipts.function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 200
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

# A thrown error, a timeout or running out of memory: more than 5 in an hour is a broken deploy or a Bedrock problem,
# not one odd receipt.
resource "aws_cloudwatch_metric_alarm" "lights_receipts_errors" {
  alarm_name          = "lights-receipts-errors"
  alarm_description   = "lights-receipts-stage failed more than 5 times in an hour: receipts by email are not being read. See /aws/lambda/lights-receipts-stage."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.lights_receipts.function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 5
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

# -------------------------------------------------------------------------------------
# Deploy (GitHub OIDC, constellation lights-receipts.yml on main, environment lights-receipts)
# -------------------------------------------------------------------------------------

# sub is GitHub's immutable form (owner and repository ids) with the environment, as family-stage-api.tf; ref pins
# main; job_workflow_ref narrows the environment to the one workflow file.
resource "aws_iam_role" "lights_receipts_deploy" {
  name                 = local.lights_receipts.deploy
  description          = "Assumed by ejc3/constellation lights-receipts.yml (main, environment lights-receipts) via GitHub OIDC: update the receipt parser's code"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "repo:ejc3@1694850/constellation@1427792887:environment:${local.lights_receipts.environment}"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = local.lights_receipts.workflow
        }
      }
    }]
  })
  tags = { Name = local.lights_receipts.deploy, Project = "constellation-lights" }
}

resource "aws_iam_role_policy" "lights_receipts_deploy" {
  name = "deploy-receipts-parser"
  role = aws_iam_role.lights_receipts_deploy.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid    = "UpdateTheFunctionsCode"
      Effect = "Allow"
      # GetFunction and GetFunctionConfiguration to wait for the update and check the handler. No
      # UpdateFunctionConfiguration: it cannot be narrowed to the handler.
      Action   = ["lambda:UpdateFunctionCode", "lambda:GetFunction", "lambda:GetFunctionConfiguration"]
      Resource = aws_lambda_function.lights_receipts.arn
    }]
  })
}

resource "github_repository_environment" "lights_receipts" {
  provider          = github.agents_md
  repository        = "constellation"
  environment       = local.lights_receipts.environment
  can_admins_bypass = false
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "lights_receipts_main" {
  provider       = github.agents_md
  repository     = "constellation"
  environment    = github_repository_environment.lights_receipts.environment
  branch_pattern = "main"
}

# Not credentials: where the deploy goes, for lights-receipts.yml.
resource "github_actions_environment_variable" "lights_receipts" {
  provider = github.agents_md
  for_each = {
    LIGHTS_RECEIPTS_DEPLOY_ROLE_ARN = aws_iam_role.lights_receipts_deploy.arn
    LIGHTS_RECEIPTS_FUNCTION        = aws_lambda_function.lights_receipts.function_name
    LIGHTS_RECEIPTS_REGION          = var.aws_region
  }
  repository    = "constellation"
  environment   = github_repository_environment.lights_receipts.environment
  variable_name = each.key
  value         = each.value

  depends_on = [github_repository_environment_deployment_policy.lights_receipts_main]
}

output "lights_receipts" {
  description = "Lights receipts by email: the parser function, its URL and region, the raw-mail bucket, and the address (<local_part>+<token>@<domain>)."
  value = {
    function   = aws_lambda_function.lights_receipts.function_name
    url        = aws_lambda_function_url.lights_receipts.function_url
    region     = var.aws_region
    bucket     = cloudflare_r2_bucket.lights_receipts.name
    domain     = local.lights_receipts_domain
    local_part = local.lights_receipts_local_part
  }
}
