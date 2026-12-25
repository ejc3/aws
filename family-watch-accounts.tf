# family-watch-accounts.tf -- tells the owner what is done inside Family's production and backup accounts, and keeps mail uncopied.
#
# WHY (dolphin-labs #8592, a condition before the first real household): family-watch.tf watches the organization's rules from
# outside. Inside the accounts, a change of whom a role trusts or of what it may do opens production, and one setting of the mail
# service keeps a copy of every message sent, sign-in codes included. Nothing told anybody of either.
#
# WHAT: the organization's trail writes a file -> S3 names it -> family-watch-accounts-read keeps what matters in a table
#   -> every 5 minutes family-watch-accounts-send makes at most two messages an account of it, on the topic of the other security
#   messages (scripts/family-watch-accounts.py says what matters, and when a message goes).
#   Two rules of the organization refuse changes of mail settings by anybody but an apply (production), and keeping copies of mail
#   by anybody at all (production and staging). A daily look into both says so if something keeps mail or passes it on all the same.
# All of it is in the main account, where the record is, so that nobody in Family's accounts can silence it.
#
# IF THIS STOPS: every hour the sender takes on a role without any rights in both accounts. AWS records that there, and the reader
# counts that very record. No such record for 4 hours is an alarm, whichever part of the way failed. Another alarm sees that the sender
# hasn't worked for an hour, and one that a file waits in the queue for what failed, where it is tried every hour.
#
# It reports; the two rules above are all that it stops. Whoever administers the main account can switch it all off.
#
# COST: about $2 a month, computed: 3 metrics ($0.90), 4 alarms on 5 metrics ($0.50), listening to the queue ($0.26), and under $0.40 for
# the functions, the table, reading the files and decrypting them, at up to some tens of thousands of files a month.

locals {
  family_watch_trail = {
    production = module.family_prod_account.account_id
    backup     = module.family_backup_account.account_id
  }
  # Staging, of which only one thing is told: what is done with the key that opens the copies of its encryption keys
  # (family-recovery-key.tf). Changes of its roles are nobody's news. Its records are read once that key is there. It has no heartbeat:
  # the same functions are proved by the other two.
  family_watch_narrow = { for name in keys(module.family_recovery_key_stage) : "staging" => module.family_account.account_id }
  family_watch_read   = merge(local.family_watch_trail, local.family_watch_narrow)
  # One account's records. CloudTrail-Digest/ is beside it and is not in it.
  family_watch_trail_prefixes = { for name, id in local.family_watch_read :
  name => "cloudtrail/AWSLogs/${data.aws_organizations_organization.current.id}/${id}/CloudTrail/" }
  family_watch_appliers = {
    production = [local.family_production_appliers.bootstrap_role_name, basename(module.family_prod_account.terraform_role_arn)]
    backup     = [local.family_production_appliers.bootstrap_role_name, basename(module.family_backup_account.terraform_role_arn)]
    staging    = ["OrganizationAccountAccessRole"]
  }
  # Whether the three alarms about silence tell anybody. Off for the first apply: with nothing counted yet they would go off at once,
  # on the owner's phone. On in the next change, once HeartbeatRead of both accounts and SenderRan have values.
  family_watch_accounts_armed = false

  # By name, not from the roles: they are made after the trail is being read, and the functions come before that.
  family_watch_heartbeat_name   = "family-watch-heartbeat"
  family_watch_heartbeats       = { for name, id in local.family_watch_trail : name => "arn:aws:iam::${id}:role/${local.family_watch_heartbeat_name}" }
  family_watch_mail_reader_name = "family-watch-mail-read"
  family_watch_mail_readers = {
    production = "arn:aws:iam::${module.family_prod_account.account_id}:role/${local.family_watch_mail_reader_name}"
    staging    = "arn:aws:iam::${module.family_account.account_id}:role/${local.family_watch_mail_reader_name}"
  }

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
          "ses:SetIdentityHeadersInNotificationsEnabled",
          "ses:SetIdentityNotificationTopic",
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

# ---------------------------------------------------------------- the roles the sender takes on in Family's accounts
locals {
  family_watch_sender_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = aws_iam_role.family_watch_accounts["send"].arn }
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
        "ses:GetIdentityNotificationAttributes",
        "ses:ListArchives",
        "ses:ListConfigurationSets",
        "ses:ListIdentities",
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
  description        = "Lets the main account's family-watch-accounts-send see whether copies of mail are kept (ejc3/aws family-watch-accounts.tf)"
  assume_role_policy = local.family_watch_sender_trust
  # After the trail is being read: making a role in production is itself reported, and the record of the apply's session has to be
  # read for it to be known as the jumpbox's.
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
  description        = "Lets the main account's family-watch-accounts-send see whether copies of mail are kept (ejc3/aws family-watch-accounts.tf)"
  assume_role_policy = local.family_watch_sender_trust
}

resource "aws_iam_role_policy" "family_watch_mail_read_staging" {
  provider = aws.family
  name     = "see-whether-copies-are-kept"
  role     = aws_iam_role.family_watch_mail_read_staging.id
  policy   = local.family_watch_mail_read_policy
}

# Without any rights: that AWS records the taking of it is all it is for.
resource "aws_iam_role" "family_watch_heartbeat_production" {
  provider           = aws.family_prod
  name               = local.family_watch_heartbeat_name
  description        = "No rights. The main account's family-watch-accounts-send takes it on every hour, to see that this is recorded (ejc3/aws family-watch-accounts.tf)"
  assume_role_policy = local.family_watch_sender_trust
  depends_on         = [aws_s3_bucket_notification.security_audit]
}

resource "aws_iam_role" "family_watch_heartbeat_backup" {
  provider           = aws.family_backup
  name               = local.family_watch_heartbeat_name
  description        = "No rights. The main account's family-watch-accounts-send takes it on every hour, to see that this is recorded (ejc3/aws family-watch-accounts.tf)"
  assume_role_policy = local.family_watch_sender_trust
  depends_on         = [aws_s3_bucket_notification.security_audit]
}

# ---------------------------------------------------------------- the table
# A row for each thing to tell, by account and event id, for 14 days. While it isn't told it is in the index too, by account. Beside
# them who took each session of an applying role, and what the last hour's messages held.
resource "aws_dynamodb_table" "family_watch_accounts" {
  name         = "family-watch-accounts"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"
  attribute {
    name = "id"
    type = "S"
  }
  attribute {
    name = "untold"
    type = "S"
  }
  global_secondary_index {
    name            = "untold"
    hash_key        = "untold"
    projection_type = "ALL"
  }
  ttl {
    attribute_name = "expires"
    enabled        = true
  }
}

# ---------------------------------------------------------------- the two functions, from one zip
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

locals {
  family_watch_accounts_functions = {
    read = {
      handler = "index.reader"
      memory  = 1024 # a file can hold 50 MB unpacked
      timeout = 300
      only    = null
      rights = [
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
        { Effect = "Allow", Action = "dynamodb:PutItem", Resource = aws_dynamodb_table.family_watch_accounts.arn },
        {
          Effect   = "Allow"
          Action   = ["sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:ReceiveMessage", "sqs:SendMessage"]
          Resource = aws_sqs_queue.family_watch_accounts_failed.arn
        },
      ]
    }
    send = {
      handler = "index.sender"
      memory  = 512
      timeout = 240
      only    = 1 # one run at a time: what it reads of the last hour's messages and writes back is then its own
      rights = [
        {
          Effect   = "Allow"
          Action   = ["dynamodb:BatchWriteItem", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query"]
          Resource = [aws_dynamodb_table.family_watch_accounts.arn, "${aws_dynamodb_table.family_watch_accounts.arn}/index/untold"]
        },
        {
          Effect   = "Allow"
          Action   = "sts:AssumeRole"
          Resource = concat(values(local.family_watch_mail_readers), values(local.family_watch_heartbeats))
        },
        { Effect = "Allow", Action = "ssm:GetParameterHistory", Resource = aws_ssm_parameter.family_watch_announced.arn },
        { Effect = "Allow", Action = ["sns:GetTopicAttributes", "sns:Publish"], Resource = aws_sns_topic.cost_alerts.arn },
      ]
    }
  }
}

resource "aws_iam_role" "family_watch_accounts" {
  for_each = toset(["read", "send"])
  name     = "family-watch-accounts-${each.key}"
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
  for_each          = toset(["read", "send"])
  name              = "/aws/lambda/family-watch-accounts-${each.key}"
  retention_in_days = 90
}

resource "aws_iam_role_policy" "family_watch_accounts" {
  for_each = local.family_watch_accounts_functions
  name     = "what-it-does"
  role     = aws_iam_role.family_watch_accounts[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(each.value.rights, [
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "Family/Watch" } }
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.family_watch_accounts[each.key].arn}:*"
      },
    ])
  })
}

resource "aws_lambda_function" "family_watch_accounts" {
  for_each                       = local.family_watch_accounts_functions
  function_name                  = "family-watch-accounts-${each.key}"
  role                           = aws_iam_role.family_watch_accounts[each.key].arn
  handler                        = each.value.handler
  runtime                        = "python3.12"
  architectures                  = ["arm64"]
  timeout                        = each.value.timeout
  memory_size                    = each.value.memory
  reserved_concurrent_executions = each.value.only
  filename                       = data.archive_file.family_watch_accounts.output_path
  source_code_hash               = data.archive_file.family_watch_accounts.output_base64sha256
  environment {
    variables = {
      SNS_TOPIC_ARN       = aws_sns_topic.cost_alerts.arn
      ANNOUNCED_PARAMETER = aws_ssm_parameter.family_watch_announced.name
      ACCOUNTS            = jsonencode({ for name, id in local.family_watch_read : id => name })
      NARROW              = jsonencode(keys(local.family_watch_narrow))
      KEY_COPIES = jsonencode(merge({ for recovery in module.family_recovery_key_stage : "staging" => merge(recovery.watched, { prefixes = concat(recovery.watched.prefixes, ["family-stage-owner"]), roles = merge(recovery.watched.roles, { mend = "family-stage-owner-mend" }) }) },
      { for recovery in module.family_recovery_key_prod : "backup" => merge(recovery.watched, { prefixes = concat(recovery.watched.prefixes, ["family-prod-owner"]), roles = merge(recovery.watched.roles, { mend = "family-prod-owner-mend" }) }) }))
      APPLIERS     = jsonencode(local.family_watch_appliers)
      JUMPBOX_ID   = aws_iam_role.jumpbox_admin[0].unique_id
      JUMPBOXES    = jsonencode([for arn in local.family_admin_instances : basename(arn)])
      MAIL_READERS = jsonencode(local.family_watch_mail_readers)
      MAIL_REGION  = local.family_primary_region
      HEARTBEAT    = local.family_watch_heartbeat_name
      TABLE        = aws_dynamodb_table.family_watch_accounts.name
    }
  }
  tags       = { Name = "family-watch-accounts-${each.key}" }
  depends_on = [aws_cloudwatch_log_group.family_watch_accounts, aws_iam_role_policy.family_watch_accounts]
}

# ---------------------------------------------------------------- the reader: each new file, and what failed
resource "aws_lambda_permission" "family_watch_accounts_trail" {
  statement_id   = "AllowTheTrailBucket"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.family_watch_accounts["read"].function_name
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
      lambda_function_arn = aws_lambda_function.family_watch_accounts["read"].arn
      events              = ["s3:ObjectCreated:*"]
      filter_prefix       = lambda_function.value
      filter_suffix       = ".json.gz"
    }
  }
  depends_on = [aws_lambda_permission.family_watch_accounts_trail]
}

resource "aws_lambda_function_event_invoke_config" "family_watch_accounts" {
  function_name                = aws_lambda_function.family_watch_accounts["read"].function_name
  maximum_retry_attempts       = 2
  maximum_event_age_in_seconds = 21600
  destination_config {
    on_failure { destination = aws_sqs_queue.family_watch_accounts_failed.arn }
  }
}

# What couldn't be dealt with after three tries. The reader gets it back from here, each by itself. One that fails again stays, hidden
# for an hour, and is then tried again, for 14 days.
resource "aws_sqs_queue" "family_watch_accounts_failed" {
  name                       = "family-watch-accounts-failed"
  message_retention_seconds  = 1209600
  visibility_timeout_seconds = 3600
  sqs_managed_sse_enabled    = true
}

resource "aws_lambda_event_source_mapping" "family_watch_accounts_failed" {
  event_source_arn = aws_sqs_queue.family_watch_accounts_failed.arn
  function_name    = aws_lambda_function.family_watch_accounts["read"].arn
  batch_size       = 1
}

# ---------------------------------------------------------------- the sender's clock
locals {
  family_watch_accounts_clock = {
    messages  = "rate(5 minutes)"
    heartbeat = "rate(1 hour)" # take on the role without rights
    mail      = "rate(1 day)"  # are copies of mail being kept
  }
  # A run for each account, so that one that fails is tried again alone.
  family_watch_accounts_runs = merge(
    { messages = { rule = "messages", input = {} } },
    { for name, arn in local.family_watch_heartbeats : "heartbeat-${name}" => { rule = "heartbeat", input = { heartbeat = arn } } },
    { for name in keys(local.family_watch_mail_readers) : "mail-${name}" => { rule = "mail", input = { mail = name } } },
  )
}

resource "aws_cloudwatch_event_rule" "family_watch_accounts" {
  for_each            = local.family_watch_accounts_clock
  name                = "family-watch-accounts-${each.key}"
  schedule_expression = each.value
}

resource "aws_cloudwatch_event_target" "family_watch_accounts" {
  for_each  = local.family_watch_accounts_runs
  rule      = aws_cloudwatch_event_rule.family_watch_accounts[each.value.rule].name
  target_id = each.key
  arn       = aws_lambda_function.family_watch_accounts["send"].arn
  input     = jsonencode(each.value.input)
  # Not before there is what it looks with and takes on.
  depends_on = [
    aws_iam_role.family_watch_heartbeat_backup, aws_iam_role.family_watch_heartbeat_production,
    aws_iam_role_policy.family_watch_mail_read_production, aws_iam_role_policy.family_watch_mail_read_staging,
  ]
}

resource "aws_lambda_permission" "family_watch_accounts_clock" {
  for_each      = local.family_watch_accounts_clock
  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_watch_accounts["send"].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_watch_accounts[each.key].arn
}

# ---------------------------------------------------------------- is it still looking
resource "aws_cloudwatch_metric_alarm" "family_watch_accounts_heartbeat" {
  for_each            = local.family_watch_trail
  alarm_name          = "family-watch-accounts-${each.key}-unseen"
  alarm_description   = "What is done in Family's ${each.key} account may not be reported now. This check takes on a role there every hour, and has read no record of that for 4 hours. See family-watch-accounts.tf."
  namespace           = "Family/Watch"
  metric_name         = "HeartbeatRead"
  dimensions          = { Account = each.key }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 4
  datapoints_to_alarm = 4
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  actions_enabled     = local.family_watch_accounts_armed
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "family_watch_accounts_sender" {
  alarm_name          = "family-watch-accounts-sender-silent"
  alarm_description   = "What is done in Family's production and backup accounts may not be reported now: the run that sends the messages has not worked for an hour. See family-watch-accounts.tf."
  namespace           = "Family/Watch"
  metric_name         = "SenderRan"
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

# On from the first apply: only a failure puts anything in the queue. No message when it clears, so that a new one doesn't announce
# that it is fine. What is being tried, or hidden until it is tried again, counts too.
resource "aws_cloudwatch_metric_alarm" "family_watch_accounts_failed" {
  alarm_name          = "family-watch-accounts-failed"
  alarm_description   = "A record of what was done in Family's accounts could not be read or kept after three tries, so a change there may not have been reported. It is tried every hour; the log of family-watch-accounts-read says why. See family-watch-accounts.tf."
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  metric_query {
    id          = "waiting"
    expression  = "visible + hidden"
    label       = "files that wait"
    return_data = true
  }
  dynamic "metric_query" {
    for_each = { visible = "ApproximateNumberOfMessagesVisible", hidden = "ApproximateNumberOfMessagesNotVisible" }
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/SQS"
        metric_name = metric_query.value
        dimensions  = { QueueName = aws_sqs_queue.family_watch_accounts_failed.name }
        stat        = "Maximum"
        period      = 3600
      }
    }
  }
}
