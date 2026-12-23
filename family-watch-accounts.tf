# family-watch-accounts.tf -- tells the owner what is done inside Family's production and backup accounts, and keeps mail uncopied.
#
# WHY (dolphin-labs #8592, a condition before the first real household): family-watch.tf watches the organization's rules from
# outside. Inside the accounts, a change of whom a role trusts or of what it may do opens production, and one setting of the mail
# service keeps a copy of every message sent, sign-in codes included. Nothing told anybody of either.
#
# WHAT:
#   the organization's trail writes what was done -> S3 names each new file of the two accounts -> scripts/family-watch-accounts.py
#     -> one plain sentence, on the topic of the other security messages. What one apply changes comes as one message.
#   a try in the main account at one of their applying roles that AWS refused is recorded only there -> part one's bus -> the same
#   function. A flood of refused or failed tries is a few messages and, after the hour, a count.
#   two rules of the organization refuse changes of mail settings by anybody but an apply (production), and keeping copies of mail
#   by anybody at all (production and staging). A daily look into both says so if something keeps mail or passes it on all the same.
# It is all in the main account, where the record is, so that nobody in Family's accounts can silence it. The two roles it looks
# with list and describe what is set up in the mail service, and nothing else.
#
# IF THIS STOPS: a file it can't deal with waits in its own queue, is tried every hour, and an alarm is on while one waits.
# Another alarm goes off when no file of an account was read for 6 hours (the jumpbox's plans make records all the time), and one
# when the run that sends an apply's message hasn't worked for an hour.
#
# It reports; the two rules above are all that it stops. Whoever administers the main account can switch it all off.
#
# COST: about $1.50 a month: 3 metrics ($0.90), 4 alarms ($0.40), and under $0.30 for the function, its table, its queue, reading
# the files and decrypting them, at up to some tens of thousands of files a month.

locals {
  family_watch_trail = {
    production = module.family_prod_account.account_id
    backup     = module.family_backup_account.account_id
  }
  # One account's records. CloudTrail-Digest/ is beside it and is not in it.
  family_watch_trail_prefixes = { for name, id in local.family_watch_trail :
  name => "cloudtrail/AWSLogs/${data.aws_organizations_organization.current.id}/${id}/CloudTrail/" }
  family_watch_appliers = {
    production = [local.family_production_appliers.bootstrap_role_name, basename(module.family_prod_account.terraform_role_arn)]
    backup     = [local.family_production_appliers.bootstrap_role_name, basename(module.family_backup_account.terraform_role_arn)]
  }
  # Whether the three alarms about silence tell anybody. Off for the first apply: with no record read and no run counted yet they
  # would go off at once, on the owner's phone. On in the next change, once TrailRead of both accounts and Collected have values.
  family_watch_accounts_armed = false

  # By name, not from the roles: the roles are made after the notification, and the function comes before it.
  family_watch_mail_reader_name = "family-watch-mail-read"
  family_watch_mail_readers = {
    production = "arn:aws:iam::${module.family_prod_account.account_id}:role/${local.family_watch_mail_reader_name}"
    staging    = "arn:aws:iam::${module.family_account.account_id}:role/${local.family_watch_mail_reader_name}"
  }

  # ---------------------------------------------------------------- refused tries from the main account
  # In us-west-1, where the applies and the work are, and us-east-1, the old global endpoint's. A try through another Region's
  # STS endpoint is recorded there, and is not seen.
  # AWS puts a refused try in the main account's records only. The role or account they were at is in errorMessage, and often nowhere
  # else. EventBridge gives a rule reading calls, which these are, only in this state, on both buses.
  family_watch_tries_state = "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"
  family_watch_applying_role_arns = flatten([for name, id in local.family_watch_trail :
  [for role in local.family_watch_appliers[name] : "arn:aws:iam::${id}:role/${role}"]])
  family_watch_root_arns = [for id in values(local.family_watch_trail) : "arn:aws:iam::${id}:root"]
  # An AssumeRole only if AWS refused it or it failed. An AssumeRoot of either account however it went: its target is named by
  # account or by root's ARN.
  family_watch_tries_pattern = jsonencode({
    source        = ["aws.sts"]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      "$or" = [
        {
          eventName    = ["AssumeRole"]
          errorCode    = [{ exists = true }]
          errorMessage = [for arn in local.family_watch_applying_role_arns : { wildcard = "*${arn}*" }]
        },
        {
          eventName         = ["AssumeRole"]
          errorCode         = [{ exists = true }]
          requestParameters = { roleArn = local.family_watch_applying_role_arns }
        },
        {
          eventName         = ["AssumeRoot"]
          requestParameters = { targetPrincipal = concat(values(local.family_watch_trail), local.family_watch_root_arns) }
        },
        {
          eventName    = ["AssumeRoot"]
          errorMessage = [for arn in local.family_watch_root_arns : { wildcard = "*${arn}*" }]
        },
      ]
    }
  })

  # ---------------------------------------------------------------- the two rules about mail
  # What production's apply uses: these two roles. Family's service itself only sends (ses:SendEmail).
  family_mail_appliers = [for name in [local.family_production_appliers.bootstrap_role_name, "family-prod-terraform"] : "arn:aws:iam::*:role/${name}"]

  # Every call of the mail service that changes something, Mail Manager's included, by how its name starts. No Send*.
  family_mail_change_actions = [
    "ses:AllowVendedLogDeliveryForResource",
    "ses:Apply*",
    "ses:Associate*",
    "ses:Cancel*",
    "ses:Clone*",
    "ses:Create*",
    "ses:Delete*",
    "ses:Deregister*",
    "ses:Disassociate*",
    "ses:Put*",
    "ses:Register*",
    "ses:Reorder*",
    "ses:Replicate*",
    "ses:Set*",
    "ses:Start*",
    "ses:Stop*",
    "ses:Tag*",
    "ses:Untag*",
    "ses:Update*",
    "ses:Verify*",
  ]

  family_mail_settings_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "MailSettingsAreTheAppliesAlone"
      Effect    = "Deny"
      Action    = local.family_mail_change_actions
      Resource  = "*"
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.family_mail_appliers } }
    }]
  })

  # What staging's applies use: its apply role, and the role this repository applies with there.
  family_mail_report_appliers = concat(local.family_mail_appliers,
  [for name in ["family-terraform", "OrganizationAccountAccessRole"] : "arn:aws:iam::*:role/${name}"])

  # The first statement is for everybody, an apply included. A report about sent mail (an event destination) holds no body, but
  # it has the headers, the subject among them, and a click's report has the link clicked: only an apply makes or changes one,
  # and the daily look reports one that takes more than bounces and complaints.
  family_mail_no_copy_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "NoMailCopiedKeptOrPassedOn"
        Effect = "Deny"
        Action = [
          # Keeping a copy of what is sent, or of what comes in.
          "ses:CreateArchive",
          "ses:PutConfigurationSetArchivingOptions",
          "ses:UpdateArchive",
          # Handing mail, or what it says, to somewhere else: rules, relays, third parties' add-ons and exports (which
          # carry subject lines).
          "ses:CreateAddonInstance",
          "ses:CreateAddonSubscription",
          "ses:CreateExportJob",
          "ses:CreateIngressPoint",
          "ses:CreateReceiptRule",
          "ses:CreateRelay",
          "ses:CreateRuleSet",
          # Rules that are there already are put to work, or copied, without being made.
          "ses:CloneReceiptRuleSet",
          "ses:SetActiveReceiptRuleSet",
          "ses:UpdateIngressPoint",
          "ses:UpdateReceiptRule",
          "ses:UpdateRelay",
          "ses:UpdateRuleSet",
        ]
        Resource = "*"
      },
      {
        Sid    = "ReportsAboutMailAreTheAppliesAlone"
        Effect = "Deny"
        Action = [
          "ses:CreateConfigurationSetEventDestination",
          "ses:PutAccountVdmAttributes",
          "ses:PutConfigurationSetVdmOptions",
          "ses:UpdateConfigurationSetEventDestination",
        ]
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.family_mail_report_appliers } }
      },
      {
        # New mail settings can name a store of copies as they are made.
        Sid      = "NoNewMailSettingsThatKeepCopies"
        Effect   = "Deny"
        Action   = "ses:CreateConfigurationSet"
        Resource = "arn:aws:ses:*:*:mailmanager-archive/*"
      },
    ]
  })
}

resource "aws_organizations_policy" "family_prod_mail_settings" {
  name        = "family-prod-mail-settings-guard"
  description = "Family production account: only the applying roles change anything in the mail service. Sending is not a change."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.family_mail_settings_policy
}

resource "aws_organizations_policy_attachment" "family_prod_mail_settings" {
  policy_id = aws_organizations_policy.family_prod_mail_settings.id
  target_id = module.family_prod_account.account_id
}

resource "aws_organizations_policy" "family_mail_keeps_no_copy" {
  name        = "family-mail-keeps-no-copy"
  description = "Family production and staging accounts: no copy of mail is kept or passed on, by anybody."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.family_mail_no_copy_policy
}

resource "aws_organizations_policy_attachment" "family_mail_keeps_no_copy" {
  for_each = {
    production = module.family_prod_account.account_id
    staging    = module.family_account.account_id
  }
  policy_id = aws_organizations_policy.family_mail_keeps_no_copy.id
  target_id = each.value
}

# ---------------------------------------------------------------- the roles the daily look is made with
locals {
  family_watch_mail_read_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.family_watch_accounts.arn }
      Action    = "sts:AssumeRole"
    }]
  })
  family_watch_mail_read_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = [
        "ses:DescribeActiveReceiptRuleSet",
        "ses:GetConfigurationSet",
        "ses:GetConfigurationSetEventDestinations",
        "ses:ListArchives",
        "ses:ListConfigurationSets",
        "ses:ListIngressPoints",
        "ses:ListReceiptRuleSets",
        "ses:ListRelays",
        "ses:ListRuleSets",
      ]
      Resource = "*"
    }]
  })
}

resource "aws_iam_role" "family_watch_mail_read_production" {
  provider           = aws.family_prod
  name               = local.family_watch_mail_reader_name
  description        = "Lets the main account's family-watch-accounts see whether copies of mail are kept (ejc3/aws family-watch-accounts.tf)"
  assume_role_policy = local.family_watch_mail_read_trust
  # After the trail is being read: making a role in production is itself reported, and the record of the apply's session has to
  # be read for it to be known as the apply's.
  depends_on = [aws_s3_bucket_notification.security_audit]
}

resource "aws_iam_role_policy" "family_watch_mail_read_production" {
  provider = aws.family_prod
  name     = "see-whether-copies-are-kept"
  role     = aws_iam_role.family_watch_mail_read_production.id
  policy   = local.family_watch_mail_read_policy
}

resource "aws_iam_role" "family_watch_mail_read_staging" {
  provider           = aws.family
  name               = local.family_watch_mail_reader_name
  description        = "Lets the main account's family-watch-accounts see whether copies of mail are kept (ejc3/aws family-watch-accounts.tf)"
  assume_role_policy = local.family_watch_mail_read_trust
}

resource "aws_iam_role_policy" "family_watch_mail_read_staging" {
  provider = aws.family
  name     = "see-whether-copies-are-kept"
  role     = aws_iam_role.family_watch_mail_read_staging.id
  policy   = local.family_watch_mail_read_policy
}

# ---------------------------------------------------------------- the function
data "archive_file" "family_watch_accounts" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-watch-accounts.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-watch-accounts.py")
  }
  source {
    filename = "family_watch.py"
    content  = file("${path.module}/scripts/family-watch.py")
  }
}

# What was sent and the applying roles' sessions, for a day; what an apply has changed until its message is sent; and what was
# counted in an hour until that is said.
resource "aws_dynamodb_table" "family_watch_accounts" {
  name         = "family-watch-accounts"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"
  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "S"
  }
  ttl {
    attribute_name = "expires"
    enabled        = true
  }
}

resource "aws_iam_role" "family_watch_accounts" {
  name = "family-watch-accounts"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_cloudwatch_log_group" "family_watch_accounts" {
  name              = "/aws/lambda/family-watch-accounts"
  retention_in_days = 90
}

resource "aws_iam_role_policy" "family_watch_accounts" {
  name = "read-the-two-accounts-records-and-report"
  role = aws_iam_role.family_watch_accounts.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = [for prefix in values(local.family_watch_trail_prefixes) : "${aws_s3_bucket.security_audit.arn}/${prefix}*"]
      },
      {
        # Only as S3 reading a file for this role.
        Effect    = "Allow"
        Action    = "kms:Decrypt"
        Resource  = aws_kms_key.security_cloudtrail.arn
        Condition = { StringEquals = { "kms:ViaService" = "s3.${var.aws_region}.amazonaws.com" } }
      },
      { Effect = "Allow", Action = "sts:AssumeRole", Resource = values(local.family_watch_mail_readers) },
      { Effect = "Allow", Action = "ssm:GetParameterHistory", Resource = aws_ssm_parameter.family_watch_announced.arn },
      { Effect = "Allow", Action = ["sns:GetTopicAttributes", "sns:Publish"], Resource = aws_sns_topic.cost_alerts.arn },
      {
        Effect   = "Allow"
        Action   = ["sqs:DeleteMessage", "sqs:ReceiveMessage", "sqs:SendMessage"]
        Resource = aws_sqs_queue.family_watch_accounts_failed.arn
      },
      {
        Effect   = "Allow"
        Action   = ["sqs:DeleteMessage", "sqs:ReceiveMessage"]
        Resource = aws_sqs_queue.family_watch_accounts_east.arn
      },
      {
        Effect   = "Allow"
        Action   = ["dynamodb:BatchGetItem", "dynamodb:BatchWriteItem", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"]
        Resource = aws_dynamodb_table.family_watch_accounts.arn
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
        Resource = "${aws_cloudwatch_log_group.family_watch_accounts.arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "family_watch_accounts" {
  function_name = "family-watch-accounts"
  role          = aws_iam_role.family_watch_accounts.arn
  handler       = "index.handler"
  runtime       = "python3.12"
  architectures = ["arm64"]
  timeout       = 120
  memory_size   = 256
  # One run at a time: what a run reads from the table and writes back (an hour's count, what is being sent) is then its own.
  # What arrives meanwhile waits in Lambda's queue and is tried again, for up to 6 hours (below). The clock can't starve the
  # files: its runs take at most 2 minutes of every 5, and 2 of every hour.
  reserved_concurrent_executions = 1
  filename                       = data.archive_file.family_watch_accounts.output_path
  source_code_hash               = data.archive_file.family_watch_accounts.output_base64sha256
  environment {
    variables = {
      SNS_TOPIC_ARN       = aws_sns_topic.cost_alerts.arn
      ANNOUNCED_PARAMETER = aws_ssm_parameter.family_watch_announced.name
      ACCOUNTS            = jsonencode({ for name, id in local.family_watch_trail : id => name })
      APPLIERS            = jsonencode(local.family_watch_appliers)
      JUMPBOX_ID          = aws_iam_role.jumpbox_admin[0].unique_id
      JUMPBOXES           = jsonencode([for arn in local.family_admin_instances : basename(arn)])
      MAIL_READERS        = jsonencode(local.family_watch_mail_readers)
      MAIL_REGION         = local.family_primary_region
      TABLE               = aws_dynamodb_table.family_watch_accounts.name
      FAILED_QUEUE        = aws_sqs_queue.family_watch_accounts_failed.url
      EAST_QUEUE          = aws_sqs_queue.family_watch_accounts_east.url
      PEOPLE              = jsonencode({ (aws_iam_role.jumpbox_admin[0].name) = "the owner's jumpbox" })
    }
  }
  tags       = { Name = "family-watch-accounts" }
  depends_on = [aws_cloudwatch_log_group.family_watch_accounts, aws_iam_role_policy.family_watch_accounts]
}

resource "aws_lambda_permission" "family_watch_accounts_trail" {
  statement_id   = "AllowTheTrailBucket"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.family_watch_accounts.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = aws_s3_bucket.security_audit.arn
  source_account = data.aws_caller_identity.current.account_id
}

# A bucket has one of these, and Terraform owns all of it: whoever adds another reader of the trail adds a block here.
resource "aws_s3_bucket_notification" "security_audit" {
  bucket = aws_s3_bucket.security_audit.id
  dynamic "lambda_function" {
    for_each = local.family_watch_trail_prefixes
    content {
      id                  = "family-watch-${lambda_function.key}"
      lambda_function_arn = aws_lambda_function.family_watch_accounts.arn
      events              = ["s3:ObjectCreated:*"]
      filter_prefix       = lambda_function.value
      filter_suffix       = ".json.gz"
    }
  }
  depends_on = [aws_lambda_permission.family_watch_accounts_trail]
}

# What could not be dealt with after three tries, until an hourly run does it.
resource "aws_sqs_queue" "family_watch_accounts_failed" {
  name                      = "family-watch-accounts-failed"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_lambda_function_event_invoke_config" "family_watch_accounts" {
  function_name                = aws_lambda_function.family_watch_accounts.function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 21600 # as long as Lambda allows: one that found the function busy is not given up
  destination_config {
    on_failure { destination = aws_sqs_queue.family_watch_accounts_failed.arn }
  }
}

# ---------------------------------------------------------------- the main account's refused tries, by part one's bus
resource "aws_cloudwatch_event_rule" "family_watch_tries_east" {
  provider      = aws.dr
  name          = "family-watch-tries"
  description   = "Refused tries at Family's applying roles, and takings of root there, to the bus family-watch in ${var.aws_region}"
  event_pattern = local.family_watch_tries_pattern
  state         = local.family_watch_tries_state
}

resource "aws_cloudwatch_event_rule" "family_watch_tries_home" {
  name          = "family-watch-tries"
  description   = "Refused tries at Family's applying roles, and takings of root there, to the bus family-watch"
  event_pattern = local.family_watch_tries_pattern
  state         = local.family_watch_tries_state
}

resource "aws_iam_role" "family_watch_tries_forward" {
  name = "family-watch-tries-forward"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnEquals = { "aws:SourceArn" = [aws_cloudwatch_event_rule.family_watch_tries_east.arn,
        aws_cloudwatch_event_rule.family_watch_tries_home.arn] }
      }
    }]
  })
}

resource "aws_iam_role_policy" "family_watch_tries_forward" {
  name = "to-the-family-watch-bus"
  role = aws_iam_role.family_watch_tries_forward.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:PutEvents"
      Resource = aws_cloudwatch_event_bus.family_watch.arn
    }]
  })
}

resource "aws_cloudwatch_event_target" "family_watch_tries_east" {
  provider  = aws.dr
  rule      = aws_cloudwatch_event_rule.family_watch_tries_east.name
  target_id = "family-watch-bus"
  arn       = aws_cloudwatch_event_bus.family_watch.arn
  role_arn  = aws_iam_role.family_watch_tries_forward.arn
  dead_letter_config { arn = aws_sqs_queue.family_watch_accounts_east.arn }
  depends_on = [aws_iam_role_policy.family_watch_tries_forward, aws_sqs_queue_policy.family_watch_accounts_east]
}

resource "aws_cloudwatch_event_target" "family_watch_tries_home" {
  rule      = aws_cloudwatch_event_rule.family_watch_tries_home.name
  target_id = "family-watch-bus"
  arn       = aws_cloudwatch_event_bus.family_watch.arn
  role_arn  = aws_iam_role.family_watch_tries_forward.arn
  dead_letter_config { arn = aws_sqs_queue.family_watch_accounts_failed.arn }
  depends_on = [aws_iam_role_policy.family_watch_tries_forward, aws_sqs_queue_policy.family_watch_accounts_failed]
}

resource "aws_cloudwatch_event_rule" "family_watch_tries" {
  name           = "family-watch-tries"
  event_bus_name = aws_cloudwatch_event_bus.family_watch.name
  event_pattern  = local.family_watch_tries_pattern
  state          = local.family_watch_tries_state
}

resource "aws_cloudwatch_event_target" "family_watch_tries" {
  event_bus_name = aws_cloudwatch_event_bus.family_watch.name
  rule           = aws_cloudwatch_event_rule.family_watch_tries.name
  target_id      = "family-watch-accounts"
  arn            = aws_lambda_function.family_watch_accounts.arn
  dead_letter_config { arn = aws_sqs_queue.family_watch_accounts_failed.arn }
  depends_on = [aws_sqs_queue_policy.family_watch_accounts_failed]
}

resource "aws_lambda_permission" "family_watch_accounts_tries" {
  statement_id  = "AllowEventBridge-tries"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_watch_accounts.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_watch_tries.arn
}

resource "aws_sqs_queue_policy" "family_watch_accounts_failed" {
  queue_url = aws_sqs_queue.family_watch_accounts_failed.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.family_watch_accounts_failed.arn
      Condition = { ArnEquals = { "aws:SourceArn" = [aws_cloudwatch_event_rule.family_watch_tries_home.arn,
      aws_cloudwatch_event_rule.family_watch_tries.arn] } }
    }]
  })
}

resource "aws_sqs_queue" "family_watch_accounts_east" {
  provider                  = aws.dr
  name                      = "family-watch-accounts-undelivered"
  message_retention_seconds = 1209600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "family_watch_accounts_east" {
  provider  = aws.dr
  queue_url = aws_sqs_queue.family_watch_accounts_east.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.family_watch_accounts_east.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.family_watch_tries_east.arn } }
    }]
  })
}

# ---------------------------------------------------------------- what runs by the clock
locals {
  family_watch_accounts_runs = {
    collect = "rate(5 minutes)" # send the message of an apply that has gone quiet
    retry   = "rate(1 hour)"    # try again what waits in the queue
    mail    = "rate(1 day)"     # are copies of mail being kept
  }
}

resource "aws_cloudwatch_event_rule" "family_watch_accounts" {
  for_each            = local.family_watch_accounts_runs
  name                = "family-watch-accounts-${each.key}"
  schedule_expression = each.value
}

resource "aws_cloudwatch_event_target" "family_watch_accounts" {
  for_each  = local.family_watch_accounts_runs
  rule      = aws_cloudwatch_event_rule.family_watch_accounts[each.key].name
  target_id = "family-watch-accounts"
  arn       = aws_lambda_function.family_watch_accounts.arn
  input     = jsonencode({ (each.key) = true })
  # Not before the daily look has what it looks with.
  depends_on = [aws_iam_role_policy.family_watch_mail_read_production, aws_iam_role_policy.family_watch_mail_read_staging]
}

resource "aws_lambda_permission" "family_watch_accounts_runs" {
  for_each      = local.family_watch_accounts_runs
  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_watch_accounts.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_watch_accounts[each.key].arn
}

# ---------------------------------------------------------------- is it still looking
resource "aws_cloudwatch_metric_alarm" "family_watch_accounts_unread" {
  for_each            = local.family_watch_trail
  alarm_name          = "family-watch-accounts-${each.key}-unread"
  alarm_description   = "No record of Family's ${each.key} account was read for 6 hours, so what is done there may not be reported. The jumpbox's plans make records all the time. See family-watch-accounts.tf."
  namespace           = "Family/Watch"
  metric_name         = "TrailRead"
  dimensions          = { Account = each.key }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 6
  datapoints_to_alarm = 6
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  actions_enabled     = local.family_watch_accounts_armed
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "family_watch_accounts_collect" {
  alarm_name          = "family-watch-accounts-collect-silent"
  alarm_description   = "What an apply changes in Family's accounts may not be reported now: the run that sends that message has not worked for an hour. See family-watch-accounts.tf."
  namespace           = "Family/Watch"
  metric_name         = "Collected"
  statistic           = "Sum"
  period              = 900
  evaluation_periods  = 4
  datapoints_to_alarm = 4
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  actions_enabled     = local.family_watch_accounts_armed
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

# One file that can't be read says nothing to the alarm above, since others are read. It waits here. On from the first apply:
# only a failure puts anything in the queue. No message when it clears, so that a new one doesn't announce that it is fine.
resource "aws_cloudwatch_metric_alarm" "family_watch_accounts_failed" {
  alarm_name          = "family-watch-accounts-failed"
  alarm_description   = "Something about Family's accounts could not be read or sent after three tries, so a change there may not have been reported. It is tried every hour; the function's log says why. See family-watch-accounts.tf."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.family_watch_accounts_failed.name }
  statistic           = "Maximum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
}
