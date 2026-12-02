mock_provider "aws" {}
mock_provider "aws" { alias = "app" }
mock_provider "cloudflare" {}

variables {
  app                  = "example-app"
  ou_name              = "Example App"
  email                = "root@example.com"
  organization_root_id = "r-example"
  region               = "us-west-1"
  global_actions       = ["iam:*"]
  appliers = {
    pinned_role_arn      = "arn:aws:iam::111122223333:role/example-admin"
    applier_instance_arn = "arn:aws:ec2:us-west-1:111122223333:instance/i-0123456789abcdef0"
  }
  email_sender = {
    zone_id         = "0123456789abcdef0123456789abcdef"
    domain          = "family-mail.example.com"
    from_local_part = "sign-in"
  }
}

run "stage_keeps_the_original_identity_and_dns" {
  command = plan

  # The AWS mock does not populate the provider's optional computed DKIM block.
  plan_options {
    target = [
      aws_ssm_parameter.pointer,
      aws_sesv2_email_identity.sender,
      aws_sesv2_email_identity_mail_from_attributes.sender,
      aws_sesv2_email_identity_feedback_attributes.sender,
      cloudflare_dns_record.sender_mail_from_mx,
      cloudflare_dns_record.sender_mail_from_spf,
    ]
  }

  assert {
    condition = (
      length(aws_sesv2_email_identity.sender) == 1 &&
      aws_sesv2_email_identity.sender[0].configuration_set_name == null &&
      !contains(keys(local.email_pointer), "configuration_set_arn") &&
      length(aws_sesv2_email_identity_feedback_attributes.sender) == 0 &&
      cloudflare_dns_record.sender_mail_from_mx[0].name == "bounce.family-mail.example.com" &&
      cloudflare_dns_record.sender_mail_from_mx[0].content == "feedback-smtp.us-west-1.amazonses.com" &&
      cloudflare_dns_record.sender_mail_from_mx[0].priority == 10 &&
      cloudflare_dns_record.sender_mail_from_spf[0].name == "bounce.family-mail.example.com" &&
      cloudflare_dns_record.sender_mail_from_spf[0].content == "\"v=spf1 include:amazonses.com ~all\""
    )
    error_message = "Existing callers own the same identity and MAIL FROM MX and SPF with no feedback overrides."
  }
}

run "the_production_identity_selects_the_new_set_and_reuses_stage_dns" {
  command = plan

  # The AWS mock does not populate the provider's optional computed DKIM block.
  plan_options {
    target = [
      aws_ssm_parameter.pointer,
      aws_sesv2_email_identity.sender,
      aws_sesv2_email_identity_mail_from_attributes.sender,
      aws_sesv2_email_identity_feedback_attributes.sender,
      cloudflare_dns_record.sender_mail_from_mx,
      cloudflare_dns_record.sender_mail_from_spf,
    ]
  }

  variables {
    email_sender = merge(var.email_sender, {
      configuration_set = {
        name = "family-prod-sign-in"
        arn  = "arn:aws:ses:us-west-1:111122223333:configuration-set/family-prod-sign-in"
      }
      email_forwarding_enabled = false
      manage_mail_from_dns     = false
    })
  }

  assert {
    condition = (
      length(aws_sesv2_email_identity.sender) == 1 &&
      aws_sesv2_email_identity.sender[0].configuration_set_name == "family-prod-sign-in" &&
      local.email_pointer.configuration_set_arn == "arn:aws:ses:us-west-1:111122223333:configuration-set/family-prod-sign-in" &&
      !aws_sesv2_email_identity_feedback_attributes.sender[0].email_forwarding_enabled &&
      aws_sesv2_email_identity_mail_from_attributes.sender[0].mail_from_domain == "bounce.family-mail.example.com" &&
      length(cloudflare_dns_record.sender_mail_from_mx) == 0 &&
      length(cloudflare_dns_record.sender_mail_from_spf) == 0
    )
    error_message = "Task SendEmail inherits the production set while production leaves the existing MAIL FROM DNS with staging."
  }
}

run "accounts_without_a_sender_provision_no_identity_or_dns" {
  command = plan

  variables {
    email_sender = null
  }

  assert {
    condition = (
      length(aws_sesv2_email_identity.sender) == 0 &&
      length(aws_sesv2_email_identity_mail_from_attributes.sender) == 0 &&
      length(aws_sesv2_email_identity_feedback_attributes.sender) == 0 &&
      length(cloudflare_dns_record.sender_dkim) == 0 &&
      length(cloudflare_dns_record.sender_mail_from_mx) == 0 &&
      length(cloudflare_dns_record.sender_mail_from_spf) == 0
    )
    error_message = "A disabled or backup account owns no sender or SES DNS."
  }
}
