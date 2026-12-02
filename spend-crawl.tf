# spend-crawl.tf -- every 15 minutes, what we spend on things billed by the minute (or second, or hour), with dimensions.
#
# WHY (owner, 2026-12-02): "crawl the spend of everything we use that bills per minute", four times an hour, with as many
# dimensions as we can get (service, kind, project or repository, person, box, CI run, session), for the claw-master
# dashboard to graph over 24 hours, a week and a month. Then (same day): scrape every provider's own BILLING endpoint, not
# estimates, wherever one exists, consume a spend feed where one is offered, and keep a runtime x price estimate only as a
# labelled fallback.
#
# WHAT: scripts/spend-crawl.py, one Lambda on rate(15 minutes). Per source, the mechanism (every row says its `basis`):
#   run-cloud     billed           GET /run-cloud/usage: cumulative seconds and costUsd per meter. The change since the
#                                  last crawl is shared among the simulators and sandboxes that ran in the window (by
#                                  seconds) for their names and tags; the shares add up to the meter exactly.
#   browserbase   billed-quantity  GET /v1/projects/{id}/usage: cumulative browser minutes and proxy bytes. No dollars in
#                                  the API, so the change is priced at the plan's rates (the two variables below) and
#                                  shared among the sessions that ran in the window. search-fetch-usage.tf keeps
#                                  polling the same counters into CloudWatch for its balance alarms; this adds dollars and
#                                  attribution, not a second watcher of the plan.
#   github        billed           GET .../settings/billing/usage?year&month&day (organization dolphin-labs-hq, user ejc3):
#                                  netAmount per product, SKU and repository. Day granularity (the API has no hour), so
#                                  each crawl REPLACES today and yesterday. INERT until spend-crawl/github holds a token:
#                                  neither the administration App nor the admin PATs may read billing (both 403,
#                                  2026-12-02), so the owner mints a read-only one (AGENTS.md, "Spend crawl").
#   aws-cur       billed           A CUR 2.0 Data Export (below): hourly, resource-level, every account in the
#                                  organization (this is the management account), with the cost allocation tags. AWS
#                                  delivers it into this bucket at least daily; the crawler reads it only when its
#                                  Manifest.json changes. This is the spend feed: nothing polls Cost Explorer (which bills
#                                  $0.01 a call).
#   aws-estimate  estimate         The fallback for the hours the export has not settled (later than its newest EC2 hour
#                                  minus CUR_SETTLE_HOURS): this account's EC2 instances that ran in the window (running,
#                                  or stopped/terminated in the last hour, still listed), times the spot price or the
#                                  on-demand list price. Member accounts (fcvm-fleet GPU hosts) appear only through the
#                                  export. An hour is counted from the export OR the estimate, never both.
#   deepseek      billed           GET /user/balance: a drop in the USD total_balance between crawls is spend; a rise is
#                                  a top-up, re-baselined and reported (spend in that same window is hidden by it).
#   scrapingdog   billed-quantity  GET /account requestUsed: credits used since the last crawl x the plan's price per
#                                  credit (variable below); a drop is the monthly credit period restarting, counted
#                                  from zero. The answer echoes the key and the account's address: never printed.
#   exa           billed           GET admin-api.exa.ai/team-management/api-keys/{id}/usage total_cost_usd per key and
#                                  day (replaces the last three days). INERT until spend-crawl/exa holds a Team
#                                  Management service key, which Exa enables per team on request.
#   cloudflare-browser-run  billed-quantity  GraphQL browserRenderingBrowserTimeUsageAdaptiveGroups with the READ-ONLY
#                                  cloudflare-observability-token: browser time per hour (replaces the last 48 hours)
#                                  x the Workers Paid price per browser hour. Not counted: the 10 included hours and
#                                  the concurrent-browser charge ($2 per averaged browser beyond 10).
#   Not crawled (no credential we hold; AGENTS.md lists what the owner would mint): Namespace, Blacksmith, MacRun.
#   Already metered elsewhere, not re-crawled: Claude/Bedrock through claw-master (namespace ClawMaster).
#
# WHERE (bucket spend-crawl-<account id>, us-west-1):
#   rollup/latest.json      the compact view the dashboard reads every crawl: 24 h at 15 minutes, a week hourly and
#                           daily, 30 days daily, by service, project, person and kind, plus top spenders and the last
#                           window's burn rate (schema: ROLLUP_SCHEMA in the script, and the claw-master-dashboard issue).
#                           The dashboard Worker's read-only key may GetObject this one key (below).
#   raw/date=YYYY-MM-DD/    every row of every crawl, JSON lines, gzip: the per-session, per-instance and per-CI-job
#                           detail the aggregates drop. Kept 400 days.
#   state/state.json.gz     the crawler's own memory (counters, aggregates, the export's fingerprint, prices).
#   cur/spend-crawl/        the AWS export, written by AWS.
# CloudWatch namespace Spend, kept to a handful of series (every dimension value is a billed custom metric):
# SpendUSD (total and by Service, for the real-time sources' last window), ActiveUnits and SourceUp by Source.
#
# The role reads seven secrets by exact ARN (run.cloud, Browserbase, DeepSeek, ScrapingDog, the Cloudflare observability
# token, spend-crawl/github and spend-crawl/exa), its bucket, EC2 instance lists and spot prices in the four regions we
# run in, and the public Price List; it writes its bucket, its log group and its namespace. Nothing else. Each secret's
# resource policy names it for that secret alone (dev-ai-services.tf, cloudflare-observability.tf, and the two below).
#
# `aws lambda invoke --function-name spend-crawl --payload '{"dry_run": true}' --cli-binary-format raw-in-base64-out
# /dev/stdout` crawls and returns what it found without writing anything.

variable "spend_crawl_browserbase_usd_per_minute" {
  description = "Spend crawl: Browserbase browser-minute price (Developer plan overage, $0.12/hour; the plan's first 100 hours are in its $20 a month)."
  type        = number
  default     = 0.002
}

variable "spend_crawl_browserbase_usd_per_gb" {
  description = "Spend crawl: Browserbase proxy data price per GB (Developer plan overage)."
  type        = number
  default     = 12
}

locals {
  spend_crawl_namespace   = "Spend"
  spend_crawl_bucket      = "spend-crawl-${data.aws_caller_identity.current.account_id}"
  spend_crawl_export_name = "spend-crawl"
  spend_crawl_cur_prefix  = "cur"
  # Where we launch EC2 (AGENTS.md, Ohio): the estimate and its IAM condition both use this list.
  spend_crawl_regions = ["us-west-1", "us-east-2", "us-west-2", "us-east-1"]
  # Tags the export carries as dimensions. Project, Purpose and Fleet are activated elsewhere (boot-race.tf,
  # fcvm-fleet-budget.tf); these are the rest the classifier reads. Each is a key already seen in billing data.
  spend_crawl_cost_tags = ["Name", "PboxOwner", "PboxLaunchedBy", "Repo", "JobId", "Role", "RunnerGroup"]
  # The search and fetch keys (dev-ai-services.tf) the crawler reads: their secret policies admit it for these alone.
  spend_crawl_search_keys = ["deepseek", "scrapingdog"]
}

variable "spend_crawl_scrapingdog_usd_per_credit" {
  description = "Spend crawl: ScrapingDog price per credit (Standard plan: $90 a month for 1,000,000 credits)."
  type        = number
  default     = 0.00009
}

variable "spend_crawl_cloudflare_browser_usd_per_hour" {
  description = "Spend crawl: Cloudflare Browser Run price per browser hour beyond the plan's 10 included hours (Workers Paid)."
  type        = number
  default     = 0.09
}

# ---------------------------------------------------------------------------------------------------------- bucket

resource "aws_s3_bucket" "spend_crawl" {
  bucket = local.spend_crawl_bucket
  tags   = { Name = "spend-crawl", Project = "spend-crawl" }
}

resource "aws_s3_bucket_public_access_block" "spend_crawl" {
  bucket                  = aws_s3_bucket.spend_crawl.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "spend_crawl" {
  bucket = aws_s3_bucket.spend_crawl.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "spend_crawl" {
  bucket = aws_s3_bucket.spend_crawl.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Versioned: the state is rewritten every crawl, and a bad write must leave the previous one to go back to.
resource "aws_s3_bucket_versioning" "spend_crawl" {
  bucket = aws_s3_bucket.spend_crawl.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_policy" "spend_crawl" {
  bucket = aws_s3_bucket.spend_crawl.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "TlsOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.spend_crawl.arn, "${aws_s3_bucket.spend_crawl.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        # The policy AWS Data Exports documents, narrowed to the export's own prefix.
        # AWS's documented Data Exports policy (dataexports-s3-bucket.html): PutObject on the whole bucket. Narrowed to
        # the export prefix, CreateExport failed on 2026-12-02 with "S3 bucket permission validation failed": the
        # validation writes outside the prefix. Still only this account's own exports (SourceArn and SourceAccount).
        Sid       = "DataExportsWritesTheExport"
        Effect    = "Allow"
        Principal = { Service = "bcm-data-exports.amazonaws.com" }
        Action    = ["s3:PutObject", "s3:GetBucketPolicy"]
        Resource  = [aws_s3_bucket.spend_crawl.arn, "${aws_s3_bucket.spend_crawl.arn}/*"]
        Condition = {
          ArnLike      = { "aws:SourceArn" = "arn:aws:bcm-data-exports:us-east-1:${data.aws_caller_identity.current.account_id}:export/*" }
          StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        }
      },
      {
        # What was crawled cannot be erased from the crawler's side; lifecycle expiry is not a principal's delete.
        Sid       = "RecordsAreNotDeletedByHand"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = ["${aws_s3_bucket.spend_crawl.arn}/raw/*", "${aws_s3_bucket.spend_crawl.arn}/state/*"]
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.spend_crawl]
}

resource "aws_s3_bucket_lifecycle_configuration" "spend_crawl" {
  bucket = aws_s3_bucket.spend_crawl.id
  rule {
    id     = "raw"
    status = "Enabled"
    filter {
      prefix = "raw/"
    }
    expiration {
      days = 400
    }
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }
  rule {
    # One version every 15 minutes: a week of them is enough to roll back a bad write.
    id     = "state"
    status = "Enabled"
    filter {
      prefix = "state/"
    }
    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }
  rule {
    id     = "rollup"
    status = "Enabled"
    filter {
      prefix = "rollup/"
    }
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }
  rule {
    # The export overwrites its period's files on every refresh; the replaced ones go after a week.
    id     = "cur"
    status = "Enabled"
    filter {
      prefix = "${local.spend_crawl_cur_prefix}/"
    }
    expiration {
      days = 400
    }
    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }
  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# ---------------------------------------------------------------------------------------------------------- the export

# Cost allocation tags only the management account can activate; activation takes up to 24 hours and applies to usage
# from then on. prevent_destroy: deleting the resource deactivates the tag for the whole organization.
resource "aws_ce_cost_allocation_tag" "spend_crawl" {
  for_each = toset(local.spend_crawl_cost_tags)
  tag_key  = each.value
  status   = "Active"

  lifecycle {
    prevent_destroy = true
  }
}

# Data Exports is a us-east-1 API (aws.dr is this account in us-east-1); the bucket is in us-west-1 with the Lambda.
# CSV with gzip, because the Lambda has only the standard library to read it; only the columns the crawler reads.
resource "aws_bcmdataexports_export" "spend_crawl" {
  provider = aws.dr
  export {
    name        = local.spend_crawl_export_name
    description = "Hourly, resource-level cost and usage for spend-crawl (spend-crawl.tf)"
    data_query {
      query_statement = join(" ", [
        "SELECT line_item_usage_start_date, line_item_usage_account_id, line_item_usage_account_name,",
        "line_item_product_code, line_item_line_item_type, line_item_usage_type, line_item_resource_id,",
        "line_item_unblended_cost, line_item_usage_amount, pricing_unit, product_region_code, resource_tags",
        "FROM COST_AND_USAGE_REPORT",
      ])
      table_configurations = {
        COST_AND_USAGE_REPORT = {
          BILLING_VIEW_ARN                      = "arn:aws:billing::${data.aws_caller_identity.current.account_id}:billingview/primary"
          TIME_GRANULARITY                      = "HOURLY"
          INCLUDE_RESOURCES                     = "TRUE"
          INCLUDE_MANUAL_DISCOUNT_COMPATIBILITY = "FALSE"
          INCLUDE_SPLIT_COST_ALLOCATION_DATA    = "FALSE"
        }
      }
    }
    destination_configurations {
      s3_destination {
        s3_bucket = aws_s3_bucket.spend_crawl.bucket
        s3_prefix = local.spend_crawl_cur_prefix
        s3_region = var.aws_region
        s3_output_configurations {
          overwrite   = "OVERWRITE_REPORT"
          format      = "TEXT_OR_CSV"
          compression = "GZIP"
          output_type = "CUSTOM"
        }
      }
    }
    refresh_cadence {
      frequency = "SYNCHRONOUS"
    }
  }
  tags       = { Name = "spend-crawl" }
  depends_on = [aws_s3_bucket_policy.spend_crawl]
}

# ---------------------------------------------------------------------------------------------------------- GitHub

# Empty until the owner puts a read-only billing token in it: {"owners": [{"name": "dolphin-labs-hq", "type": "org",
# "token": "..."}, {"name": "ejc3", "type": "user", "token": "..."}]}. The crawler reports the source "unconfigured"
# (not an error) while it has no value.
resource "aws_secretsmanager_secret" "spend_crawl_github" {
  name                    = "spend-crawl/github"
  description             = "Read-only GitHub billing tokens for spend-crawl (JSON: owners [{name, type org|user, token}]). Value set out of band; see spend-crawl.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "spend-crawl/github", Project = "spend-crawl" }
}

resource "aws_secretsmanager_secret_policy" "spend_crawl_github" {
  secret_arn = aws_secretsmanager_secret.spend_crawl_github.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndTheCrawlerCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.spend_crawl_github.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.spend_crawl.arn]) } }
    }]
  })
}

# ---------------------------------------------------------------------------------------------------------- Exa

# Empty until the owner holds an Exa Team Management service key (Exa enables it per team, on request):
# {"service_key": "...", "api_keys": [{"id": "<key publicId>", "name": "<what it is for>"}]}. The crawler then reads
# each key's daily cost. Reported "unconfigured" (not an error) while it has no value.
resource "aws_secretsmanager_secret" "spend_crawl_exa" {
  name                    = "spend-crawl/exa"
  description             = "Exa Team Management service key and the API key ids whose usage spend-crawl reads (JSON: service_key, api_keys [{id, name}]). Value set out of band; see spend-crawl.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "spend-crawl/exa", Project = "spend-crawl" }
}

resource "aws_secretsmanager_secret_policy" "spend_crawl_exa" {
  secret_arn = aws_secretsmanager_secret.spend_crawl_exa.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndTheCrawlerCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.spend_crawl_exa.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.spend_crawl.arn]) } }
    }]
  })
}

# ---------------------------------------------------------------------------------------------------------- the Lambda

data "archive_file" "spend_crawl" {
  type        = "zip"
  output_path = "${path.module}/.terraform/spend-crawl.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/spend-crawl.py")
  }
}

resource "aws_iam_role" "spend_crawl" {
  name = "spend-crawl"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# No AWSLambdaBasicExecutionRole: it would let the role create log groups and write to every one. This is the whole grant.
resource "aws_iam_role_policy" "spend_crawl" {
  name = "spend-crawl"
  role = aws_iam_role.spend_crawl.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadTheProviderKeys"
        Effect = "Allow"
        Action = "secretsmanager:GetSecretValue"
        Resource = concat([
          aws_secretsmanager_secret.run_cloud_api_key.arn,
          aws_secretsmanager_secret.browserbase.arn,
          aws_secretsmanager_secret.spend_crawl_github.arn,
          aws_secretsmanager_secret.spend_crawl_exa.arn,
          aws_secretsmanager_secret.cloudflare_observability_token.arn,
        ], [for k in local.spend_crawl_search_keys : aws_secretsmanager_secret.search_fetch_api_key[k].arn])
      },
      {
        # Without ListBucket a missing key answers 403, not 404, and the first crawl could not tell "no state yet".
        Sid      = "ListItsBucket"
        Effect   = "Allow"
        Action   = "s3:ListBucket"
        Resource = aws_s3_bucket.spend_crawl.arn
      },
      {
        Sid      = "ReadAndWriteItsState"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.spend_crawl.arn}/state/*"
      },
      {
        Sid      = "WriteRecordsAndRollup"
        Effect   = "Allow"
        Action   = "s3:PutObject"
        Resource = ["${aws_s3_bucket.spend_crawl.arn}/raw/*", "${aws_s3_bucket.spend_crawl.arn}/rollup/*"]
      },
      {
        Sid      = "ReadTheExport"
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "${aws_s3_bucket.spend_crawl.arn}/${local.spend_crawl_cur_prefix}/*"
      },
      {
        # Neither action supports resource-level permissions; the region condition is the scope.
        Sid       = "ListInstancesAndSpotPrices"
        Effect    = "Allow"
        Action    = ["ec2:DescribeInstances", "ec2:DescribeSpotPriceHistory"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.spend_crawl_regions } }
      },
      {
        Sid      = "PublicListPrices"
        Effect   = "Allow"
        Action   = "pricing:GetProducts"
        Resource = "*"
      },
      {
        Sid      = "WriteItsOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.spend_crawl.arn}:*"
      },
      {
        # PutMetricData cannot be resource scoped; the namespace condition is the scope.
        Sid       = "PublishOnlyItsNamespace"
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = local.spend_crawl_namespace } }
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "spend_crawl" {
  name              = "/aws/lambda/spend-crawl"
  retention_in_days = 30
}

resource "aws_lambda_function" "spend_crawl" {
  function_name    = "spend-crawl"
  role             = aws_iam_role.spend_crawl.arn
  handler          = "index.lambda_handler"
  runtime          = "python3.12"
  timeout          = 600
  memory_size      = 1024 # the export's CSV is streamed, but a month of hourly rows still aggregates in memory
  filename         = data.archive_file.spend_crawl.output_path
  source_code_hash = data.archive_file.spend_crawl.output_base64sha256
  # One writer of state/state.json.gz: a slow run and the next scheduled one never overlap.
  reserved_concurrent_executions = 1

  environment {
    variables = {
      BUCKET                     = aws_s3_bucket.spend_crawl.bucket
      ACCOUNT_ID                 = data.aws_caller_identity.current.account_id
      METRIC_NAMESPACE           = local.spend_crawl_namespace
      RUN_CLOUD_SECRET_ID        = aws_secretsmanager_secret.run_cloud_api_key.name
      RUN_CLOUD_API_URL          = "https://api.run.cloud"
      BROWSERBASE_SECRET_ID      = aws_secretsmanager_secret.browserbase.name
      BROWSERBASE_USD_PER_MINUTE = tostring(var.spend_crawl_browserbase_usd_per_minute)
      BROWSERBASE_USD_PER_GB     = tostring(var.spend_crawl_browserbase_usd_per_gb)
      GITHUB_SECRET_ID           = aws_secretsmanager_secret.spend_crawl_github.name
      DEEPSEEK_SECRET_ID         = aws_secretsmanager_secret.search_fetch_api_key["deepseek"].name
      SCRAPINGDOG_SECRET_ID      = aws_secretsmanager_secret.search_fetch_api_key["scrapingdog"].name
      SCRAPINGDOG_USD_PER_CREDIT = tostring(var.spend_crawl_scrapingdog_usd_per_credit)
      EXA_SECRET_ID              = aws_secretsmanager_secret.spend_crawl_exa.name
      CF_OBSERVABILITY_SECRET_ID = aws_secretsmanager_secret.cloudflare_observability_token.name
      CF_ACCOUNT_ID              = var.cloudflare_account_id
      CF_BROWSER_USD_PER_HOUR    = tostring(var.spend_crawl_cloudflare_browser_usd_per_hour)
      CUR_PREFIX                 = local.spend_crawl_cur_prefix
      CUR_EXPORT_NAME            = local.spend_crawl_export_name
      CUR_SETTLE_HOURS           = "6"
      ESTIMATE_REGIONS           = join(",", local.spend_crawl_regions)
    }
  }

  tags = { Name = "spend-crawl", Project = "spend-crawl" }

  # The log group exists before the first run (the role could not create it), and the first run can already read the
  # keys: each secret's resource policy names this role.
  depends_on = [
    aws_cloudwatch_log_group.spend_crawl,
    aws_iam_role_policy.spend_crawl,
    aws_secretsmanager_secret_policy.run_cloud_api_key,
    aws_secretsmanager_secret_policy.browserbase,
    aws_secretsmanager_secret_policy.spend_crawl_github,
    aws_secretsmanager_secret_policy.spend_crawl_exa,
    aws_secretsmanager_secret_policy.search_fetch_api_key,
    aws_secretsmanager_secret_policy.cloudflare_observability_token,
  ]
}

resource "aws_cloudwatch_event_rule" "spend_crawl" {
  name                = "spend-crawl-every-15-minutes"
  description         = "Crawl per-minute spend (run.cloud, Browserbase, GitHub, AWS) into the spend-crawl bucket"
  schedule_expression = "rate(15 minutes)"
}

resource "aws_cloudwatch_event_target" "spend_crawl" {
  rule = aws_cloudwatch_event_rule.spend_crawl.name
  arn  = aws_lambda_function.spend_crawl.arn
}

# No automatic retry: the next crawl covers the missed window (counters and the export are cumulative).
resource "aws_lambda_function_event_invoke_config" "spend_crawl" {
  function_name          = aws_lambda_function.spend_crawl.function_name
  maximum_retry_attempts = 0
}

resource "aws_lambda_permission" "spend_crawl" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.spend_crawl.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.spend_crawl.arn
}

# Twice in 30 minutes, not once: one provider blip is retried by the next crawl and loses nothing.
resource "aws_cloudwatch_metric_alarm" "spend_crawl_errors" {
  alarm_name          = "spend-crawl-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 1800
  statistic           = "Sum"
  threshold           = 2
  alarm_description   = "spend-crawl failed twice in 30 minutes: a provider's billing API is unreachable or changed (SourceUp in namespace Spend, and the log, say which)."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  treat_missing_data  = "notBreaching"
  dimensions          = { FunctionName = aws_lambda_function.spend_crawl.function_name }
}

resource "aws_cloudwatch_metric_alarm" "spend_crawl_not_running" {
  alarm_name          = "spend-crawl-not-running"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  metric_name         = "Invocations"
  namespace           = "AWS/Lambda"
  period              = 900
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "spend-crawl has not run for 45 minutes (it runs every 15): the spend dashboard is going stale."
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  treat_missing_data  = "breaching"
  dimensions          = { FunctionName = aws_lambda_function.spend_crawl.function_name }
}

# ---------------------------------------------------------------------------------------------------------- the dashboard

# The claw-master dashboard Worker's read-only key (claw-master-dashboard-site.tf) may read the rollup and nothing else in
# the bucket. A policy of its own, so the CloudWatch grant beside it is unchanged.
resource "aws_iam_user_policy" "claw_master_dashboard_spend" {
  name = "read-spend-rollup"
  user = aws_iam_user.claw_master_dashboard.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "ReadTheSpendRollup"
      Effect   = "Allow"
      Action   = "s3:GetObject"
      Resource = "${aws_s3_bucket.spend_crawl.arn}/rollup/latest.json"
    }]
  })
}

output "spend_crawl" {
  description = "Where the spend crawl's data is (the claw-master dashboard reads rollup_key)"
  value = {
    bucket        = aws_s3_bucket.spend_crawl.bucket
    region        = var.aws_region
    rollup_key    = "rollup/latest.json"
    raw_prefix    = "raw/"
    github_secret = aws_secretsmanager_secret.spend_crawl_github.name
    namespace     = local.spend_crawl_namespace
  }
}
