mock_provider "aws" {}

mock_provider "cloudflare" {}

variables {
  account_id   = "111122223333"
  region       = "us-west-1"
  name         = "family-stage-test-inbox"
  zone_id      = "0123456789abcdef0123456789abcdef"
  domain       = "family-test.example.com"
  sender       = "sign-in@family-mail.example.com"
  ses_ranges   = ["192.0.2.0/24"]
  alarm_topics = ["arn:aws:sns:us-west-1:111122223333:alarms"]
  reader = {
    oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/token.actions.githubusercontent.com"
    subject           = "repo:example@1/app@2:environment:family-stage-test-inbox"
    workflow          = "example/app/.github/workflows/family-deletion-check.yml@refs/heads/main"
  }
}

run "the_filter_is_asked_first_and_waited_for" {
  command = plan
  # A mocked SES gives no DKIM tokens, so the three records made of them are left out, here and below.
  plan_options {
    target = [
      cloudflare_dns_record.mx,
      aws_cloudwatch_metric_alarm.rule,
      aws_s3_bucket_lifecycle_configuration.mail,
      aws_s3_bucket_server_side_encryption_configuration.mail,
      aws_iam_role_policy.reader,
      aws_iam_policy.reader_most,
    ]
  }

  assert {
    condition = (
      [for a in aws_ses_receipt_rule.family_only.lambda_action : "${a.position} ${a.invocation_type}"] == ["1 RequestResponse"] &&
      [for a in aws_ses_receipt_rule.family_only.s3_action : "${a.position} ${a.bucket_name}"] == ["2 family-stage-test-inbox-111122223333"] &&
      aws_ses_receipt_rule.family_only.recipients == toset(["family-test.example.com"]) &&
      aws_ses_receipt_rule.family_only.scan_enabled && aws_ses_receipt_rule.family_only.tls_policy == "Require" &&
      aws_lambda_function.filter.environment[0].variables.SENDER == "sign-in@family-mail.example.com"
    )
    error_message = "A message must be stored only after the filter, waited for, has let it through."
  }

  assert {
    condition = (
      aws_ses_receipt_filter.nobody.cidr == "0.0.0.0/0" && aws_ses_receipt_filter.nobody.policy == "Block" &&
      [for f in aws_ses_receipt_filter.ses : "${f.policy} ${f.cidr}"] == ["Allow 192.0.2.0/24"]
    )
    error_message = "Only SES's own senders may connect."
  }

  assert {
    condition     = toset(keys(aws_cloudwatch_metric_alarm.rule)) == toset(["expired", "failed", "flood"])
    error_message = "A flood and a rule that fails must be heard of."
  }

  assert {
    condition = (
      cloudflare_dns_record.mx.type == "MX" && cloudflare_dns_record.mx.name == "family-test.example.com" &&
      cloudflare_dns_record.mx.content == "inbound-smtp.us-west-1.amazonaws.com"
    )
    error_message = "Mail for the test subdomain, and only that, must arrive at SES in this Region."
  }
}

run "one_job_reads_and_nobody_else" {
  command = plan
  plan_options {
    target = [
      cloudflare_dns_record.mx,
      aws_cloudwatch_metric_alarm.rule,
      aws_s3_bucket_lifecycle_configuration.mail,
      aws_s3_bucket_server_side_encryption_configuration.mail,
      aws_iam_role_policy.reader,
      aws_iam_policy.reader_most,
    ]
  }

  assert {
    condition = jsondecode(aws_iam_policy.reader_most.policy).Statement == jsondecode(jsonencode([
      { Effect = "Allow", Action = "s3:ListBucket", Resource = "arn:aws:s3:::family-stage-test-inbox-111122223333" },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:DeleteObject"], Resource = "arn:aws:s3:::family-stage-test-inbox-111122223333/*" },
      { Effect = "Deny", NotAction = ["s3:ListBucket", "s3:GetObject", "s3:DeleteObject"], Resource = "*" },
      { Effect = "Deny", Action = "s3:*", NotResource = ["arn:aws:s3:::family-stage-test-inbox-111122223333", "arn:aws:s3:::family-stage-test-inbox-111122223333/*"] },
    ]))
    error_message = "The reader's boundary allows three calls on the one bucket and denies everything else."
  }

  assert {
    condition = jsondecode(aws_s3_bucket_policy.mail.policy).Statement == jsondecode(jsonencode([
      {
        Sid       = "TheInboxsRuleWrites"
        Effect    = "Allow"
        Principal = { Service = "ses.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "arn:aws:s3:::family-stage-test-inbox-111122223333/*"
        Condition = { StringEquals = {
          "aws:SourceAccount" = "111122223333"
          "aws:SourceArn"     = "arn:aws:ses:us-west-1:111122223333:receipt-rule-set/family-stage-test-inbox:receipt-rule/family-only"
        } }
      },
      {
        Sid       = "NobodyButTheCheckReads"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource  = "arn:aws:s3:::family-stage-test-inbox-111122223333/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = "arn:aws:iam::111122223333:role/family-stage-test-inbox-reader" } }
      },
      {
        Sid       = "EncryptedInTransit"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = ["arn:aws:s3:::family-stage-test-inbox-111122223333", "arn:aws:s3:::family-stage-test-inbox-111122223333/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]))
    error_message = "Only the inbox's rule may write a message, and only the check's role may read one."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role.reader.assume_role_policy).Statement == jsondecode(jsonencode([{
        Sid       = "TheChecksJob"
        Effect    = "Allow"
        Principal = { Federated = "arn:aws:iam::111122223333:oidc-provider/token.actions.githubusercontent.com" }
        Action    = "sts:AssumeRoleWithWebIdentity"
        Condition = { StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "repo:example@1/app@2:environment:family-stage-test-inbox"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "example/app/.github/workflows/family-deletion-check.yml@refs/heads/main"
        } }
      }])) &&
      jsondecode(aws_iam_role_policy.reader.policy).Statement == jsondecode(jsonencode([
        { Effect = "Allow", Action = "s3:ListBucket", Resource = "arn:aws:s3:::family-stage-test-inbox-111122223333" },
        { Effect = "Allow", Action = ["s3:GetObject", "s3:DeleteObject"], Resource = "arn:aws:s3:::family-stage-test-inbox-111122223333/*" },
      ]))
    )
    error_message = "The reader is one workflow on main in its own environment, and may read and delete this mail and nothing else."
  }

  assert {
    condition = (
      aws_s3_bucket_lifecycle_configuration.mail.rule[0].status == "Enabled" &&
      aws_s3_bucket_lifecycle_configuration.mail.rule[0].expiration[0].days == 1 &&
      aws_s3_bucket_public_access_block.mail.block_public_policy && aws_s3_bucket_public_access_block.mail.restrict_public_buckets
    )
    error_message = "The mail must be private, and gone after a day."
  }
}

run "a_reader_on_a_branch_is_refused" {
  command = plan
  plan_options {
    target = [
      cloudflare_dns_record.mx,
      aws_cloudwatch_metric_alarm.rule,
      aws_s3_bucket_lifecycle_configuration.mail,
      aws_s3_bucket_server_side_encryption_configuration.mail,
      aws_iam_role_policy.reader,
      aws_iam_policy.reader_most,
    ]
  }
  variables {
    reader = {
      oidc_provider_arn = "arn:aws:iam::111122223333:oidc-provider/token.actions.githubusercontent.com"
      subject           = "repo:example@1/app@2:environment:family-stage-test-inbox"
      workflow          = "example/app/.github/workflows/family-deletion-check.yml@refs/heads/other"
    }
  }
  expect_failures = [var.reader]
}

run "a_sender_at_the_inbox_itself_is_refused" {
  command = plan
  plan_options {
    target = [
      cloudflare_dns_record.mx,
      aws_cloudwatch_metric_alarm.rule,
      aws_s3_bucket_lifecycle_configuration.mail,
      aws_s3_bucket_server_side_encryption_configuration.mail,
      aws_iam_role_policy.reader,
      aws_iam_policy.reader_most,
    ]
  }
  variables {
    sender = "someone@family-test.example.com"
  }
  expect_failures = [var.sender]
}
