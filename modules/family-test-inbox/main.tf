# A mailbox for tests, in an account that receives no other mail: throwaway accounts sign in the ordinary way, with a code sent by
# email, and one check reads the code here (dolphin-labs-hq/dolphin-labs#8360). Family itself has no other way in for it.
#
#   - Mail to any address at `domain` arrives at SES, which takes it only from SES's own senders. A function then lets
#     through only what Family's sender sent, proved by DMARC (filter.py); the rest is dropped before it is stored.
#   - What is let through is kept, encrypted, for a day or two (S3 expires by whole days), or until the check reads it.
#   - One role reads and deletes it: the check's own job, on main. The bucket refuses everybody else, administration too,
#     as long as nobody changes the bucket's policy, that role's trust, the rule or the function.

variable "account_id" { type = string }

variable "region" { type = string }

variable "name" {
  type        = string
  description = "What everything here is called, such as family-stage-test-inbox."
}

variable "zone_id" {
  type        = string
  description = "The Cloudflare zone that `domain` is in."
}

variable "domain" {
  type        = string
  description = "The subdomain whose mail arrives here. Nothing else may use it."
}

variable "sender" {
  type        = string
  description = "The one address whose mail is kept: the one Family's sign-in codes come from."
  validation {
    condition     = can(regex("^[a-z0-9._-]+@[a-z0-9.-]+$", var.sender)) && !endswith(var.sender, "@${var.domain}")
    error_message = "The sender is one lower-case address, and not one of the inbox's own."
  }
}

variable "ses_ranges" {
  type        = list(string)
  description = "The addresses SES sends from: the ip4 ranges of amazonses.com's SPF record. Mail from anywhere else is refused."
  validation {
    condition     = length(var.ses_ranges) > 0 && alltrue([for r in var.ses_ranges : can(cidrnetmask(r))])
    error_message = "IPv4 ranges, at least one."
  }
}

variable "alarm_topics" {
  type        = list(string)
  default     = []
  description = "Where to say that much mail arrives, or that the rule could not be run. A list, so that a plan knows whether there is one. Empty: no alarms."
}

variable "reader" {
  type = object({
    oidc_provider_arn = string
    subject           = string
    workflow          = string
  })
  description = "The one GitHub job that reads the mail: its environment (the token's `sub`) and its workflow file."
  validation {
    condition     = endswith(var.reader.workflow, "@refs/heads/main") && strcontains(var.reader.subject, ":environment:")
    error_message = "The reader is a workflow on main, in an environment of its own."
  }
}

locals {
  # Written out, not read from the resources, so that a plan shows who may do what (tests/inbox.tftest.hcl). The rule's has
  # to be: SES makes the rule only once it has both permissions that name it.
  bucket     = "${var.name}-${var.account_id}"
  bucket_arn = "arn:aws:s3:::${local.bucket}"
  reader_arn = "arn:aws:iam::${var.account_id}:role/${var.name}-reader"
  rule_arn   = "arn:aws:ses:${var.region}:${var.account_id}:receipt-rule-set/${var.name}:receipt-rule/family-only"
  from_ses = {
    "aws:SourceAccount" = var.account_id
    "aws:SourceArn"     = local.rule_arn
  }
  oidc = "token.actions.githubusercontent.com"
  tags = { Name = var.name }
}

# The domain ------------------------------------------------------------------------------------------------------------

# SES takes mail only for a domain that is proved to be ours. Nothing is given the right to send from it.
resource "aws_sesv2_email_identity" "inbox" {
  email_identity = var.domain
  tags           = local.tags
}

# count, not for_each: the three tokens are known only once the identity exists.
resource "cloudflare_dns_record" "dkim" {
  count   = 3
  zone_id = var.zone_id
  name    = "${aws_sesv2_email_identity.inbox.dkim_signing_attributes[0].tokens[count.index]}._domainkey.${var.domain}"
  type    = "CNAME"
  content = "${aws_sesv2_email_identity.inbox.dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"
  proxied = false
  ttl     = 1
  comment = "Proves the test inbox's domain to SES; modules/family-test-inbox"
}

resource "cloudflare_dns_record" "mx" {
  zone_id  = var.zone_id
  name     = var.domain
  type     = "MX"
  content  = "inbound-smtp.${var.region}.amazonaws.com"
  priority = 10
  proxied  = false
  ttl      = 1
  comment  = "Mail for Family's test inbox arrives at SES; modules/family-test-inbox"

  # Nothing arrives before there is a rule for it, and before strangers' servers are refused.
  depends_on = [aws_ses_active_receipt_rule_set.this, aws_ses_receipt_filter.nobody, aws_ses_receipt_filter.ses]
}

# Who may connect -------------------------------------------------------------------------------------------------------

# Refused before SES takes the message, so it costs nothing and reaches no function. These lists are the account's own in
# this Region, whatever rule set is active. An allowed range wins over the block. When SES takes new ranges, no code
# arrives and the check goes red: add them here.
resource "aws_ses_receipt_filter" "nobody" {
  name   = "${var.name}-nobody-else"
  cidr   = "0.0.0.0/0"
  policy = "Block"

  # The allowed ones first, or Family's own code could be refused meanwhile.
  depends_on = [aws_ses_receipt_filter.ses]
}

resource "aws_ses_receipt_filter" "ses" {
  for_each = toset(var.ses_ranges)
  name     = "${var.name}-ses-${replace(replace(each.value, ".", "-"), "/", "-")}"
  cidr     = each.value
  policy   = "Allow"
}

# The filter ------------------------------------------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "filter" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = 14
  tags              = local.tags
}

resource "aws_iam_role" "filter" {
  name = "${var.name}-filter"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "filter" {
  name = "write-its-log"
  role = aws_iam_role.filter.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/lambda/${var.name}:*" }]
  })
}

data "archive_file" "filter" {
  type        = "zip"
  output_path = "${path.root}/.terraform/${var.name}.zip"
  source {
    filename = "filter.py"
    content  = file("${path.module}/filter.py")
  }
}

resource "aws_lambda_function" "filter" {
  function_name    = var.name
  role             = aws_iam_role.filter.arn
  runtime          = "python3.13"
  handler          = "filter.handler"
  architectures    = ["arm64"]
  filename         = data.archive_file.filter.output_path
  source_code_hash = data.archive_file.filter.output_base64sha256
  timeout          = 10
  environment {
    variables = { SENDER = var.sender }
  }
  tags       = local.tags
  depends_on = [aws_cloudwatch_log_group.filter, aws_iam_role_policy.filter]
}

resource "aws_lambda_permission" "ses" {
  statement_id   = "AllowTheInboxsRule"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.filter.function_name
  principal      = "ses.amazonaws.com"
  source_account = var.account_id
  source_arn     = local.rule_arn
}

# The rule --------------------------------------------------------------------------------------------------------------

# An account has one active rule set in a Region. Family receives no other mail in this one.
resource "aws_ses_receipt_rule_set" "this" {
  rule_set_name = var.name
}

resource "aws_ses_active_receipt_rule_set" "this" {
  rule_set_name = aws_ses_receipt_rule_set.this.rule_set_name
  depends_on    = [aws_ses_receipt_rule.family_only]
}

resource "aws_ses_receipt_rule" "family_only" {
  name          = "family-only"
  rule_set_name = aws_ses_receipt_rule_set.this.rule_set_name
  recipients    = [var.domain]
  enabled       = true
  scan_enabled  = true
  tls_policy    = "Require"

  # Asked first, and waited for: its STOP_RULE_SET is what keeps a message out of the bucket.
  lambda_action {
    position        = 1
    function_arn    = aws_lambda_function.filter.arn
    invocation_type = "RequestResponse"
  }

  s3_action {
    position    = 2
    bucket_name = local.bucket
  }

  depends_on = [aws_lambda_permission.ses, aws_s3_bucket_policy.mail]
}

# The mail --------------------------------------------------------------------------------------------------------------

resource "aws_s3_bucket" "mail" {
  bucket        = local.bucket
  force_destroy = true # a day of codes that are good for ten minutes
  tags          = local.tags
}

resource "aws_s3_bucket_public_access_block" "mail" {
  bucket                  = aws_s3_bucket.mail.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "mail" {
  bucket = aws_s3_bucket.mail.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

# Never versioned, so what is deleted or a day old is gone.
resource "aws_s3_bucket_lifecycle_configuration" "mail" {
  bucket = aws_s3_bucket.mail.id
  rule {
    id     = "a-day"
    status = "Enabled"
    filter {}
    expiration { days = 1 }
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}

resource "aws_s3_bucket_policy" "mail" {
  bucket = aws_s3_bucket.mail.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "TheInboxsRuleWrites"
        Effect    = "Allow"
        Principal = { Service = "ses.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${local.bucket_arn}/*"
        Condition = { StringEquals = local.from_ses }
      },
      {
        Sid       = "NobodyButTheCheckReads"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource  = "${local.bucket_arn}/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.reader_arn } }
      },
      {
        Sid       = "EncryptedInTransit"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.bucket_arn, "${local.bucket_arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
  # The one it names is made first, so that nobody has the bucket before its reader is known.
  depends_on = [aws_s3_bucket_public_access_block.mail, aws_iam_role.reader]
}

# The reader ------------------------------------------------------------------------------------------------------------

# The most the role can ever do, whatever is added to it later or granted to it elsewhere: these three calls on this
# bucket. Denied outright, not merely left out, so that no resource's own policy can add to it.
resource "aws_iam_policy" "reader_most" {
  name = "${var.name}-reader-most"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "s3:ListBucket", Resource = local.bucket_arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:DeleteObject"], Resource = "${local.bucket_arn}/*" },
      { Effect = "Deny", NotAction = ["s3:ListBucket", "s3:GetObject", "s3:DeleteObject"], Resource = "*" },
      { Effect = "Deny", Action = "s3:*", NotResource = [local.bucket_arn, "${local.bucket_arn}/*"] },
    ]
  })
  tags = local.tags
}

# TRUST: one workflow file on main, in one GitHub environment, for an hour at a time.
resource "aws_iam_role" "reader" {
  permissions_boundary = aws_iam_policy.reader_most.arn
  name                 = "${var.name}-reader"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TheChecksJob"
      Effect    = "Allow"
      Principal = { Federated = var.reader.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = { StringEquals = {
        "${local.oidc}:aud"              = "sts.amazonaws.com"
        "${local.oidc}:sub"              = var.reader.subject
        "${local.oidc}:ref"              = "refs/heads/main"
        "${local.oidc}:job_workflow_ref" = var.reader.workflow
      } }
    }]
  })
  tags = local.tags
}

resource "aws_iam_role_policy" "reader" {
  name = "read-and-delete-the-mail"
  role = aws_iam_role.reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "s3:ListBucket", Resource = local.bucket_arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:DeleteObject"], Resource = "${local.bucket_arn}/*" },
    ]
  })
}

# The alarms ------------------------------------------------------------------------------------------------------------

# A check run brings a handful of messages. Much more is somebody's flood; a rule that fails is a filter that could not be
# asked.
locals {
  alarms = length(var.alarm_topics) == 0 ? {} : {
    flood   = { metric = "Received", over = 100, says = "More than 100 messages in an hour arrived at the test inbox" }
    failed  = { metric = "PublishFailure", over = 0, says = "The test inbox's rule failed: its filter may not be running" }
    expired = { metric = "PublishExpired", over = 0, says = "The test inbox's rule gave up on a message" }
  }
}

resource "aws_cloudwatch_metric_alarm" "rule" {
  for_each            = local.alarms
  alarm_name          = "${var.name}-${each.key}"
  alarm_description   = "${each.value.says} (SES email receiving, this account and Region; modules/family-test-inbox)."
  namespace           = "AWS/SES"
  metric_name         = each.value.metric
  dimensions          = { RuleName = aws_ses_receipt_rule.family_only.name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = each.value.over
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.alarm_topics
  tags                = local.tags
}

output "bucket" {
  value = aws_s3_bucket.mail.id
}

output "reader_role_arn" {
  value = aws_iam_role.reader.arn
}
