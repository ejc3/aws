# family-stage-test-inbox.tf
#
# The mailbox that lets a check on staging see a real account deletion through to its end, with throwaway accounts that sign
# in as anyone does (dolphin-labs-hq/dolphin-labs#8360, a condition for production's first household:
# dolphin-labs-hq/dolphin-labs#8192). What it holds and who may read it: modules/family-test-inbox.
#
# WHERE: the dev-staging account (dev-staging-account.tf), not one of Family's. It is this repository's account for trying
# things AND its recovery account: it holds backup copies of the fleet that can't be deleted, and its GitHub role for CI was
# retired (dev-staging-bootstrap.tf). The check's reader is the first working GitHub role there since. It may read and delete
# in one bucket and nothing else, and no other role trusts that account's GitHub sign-in (the test below). Family's accounts keep no copy of mail (family-watch-accounts.tf, the organisation policy that also refuses
# every receiving rule there), and a real person's mailbox is outside them too. The reader has no way from there into
# Family's accounts, nor Family's anything into it.
#
# The one thing in Family's staging account: the domain is verified there as well, as a RECIPIENT. That account is in
# Amazon's sandbox, which mails only addresses and domains verified in it, so without this no code would leave. Nothing
# may send FROM the domain: its own policy below refuses it, and Family's task role sends from its one address only
# (dolphin-labs apps/family/infra, ses:FromAddress). scripts/test-family-test-inbox-place.py holds all of this.
#
# BEFORE THE FIRST APPLY: the account has one active receiving rule set in a Region, and this takes its place. Nothing in
# this repository has one there; look anyway (`aws ses describe-active-receipt-rule-set`, in dev-staging) and stop if there
# is one.
#
# ON: the owner agreed on 2026-12-24 to its one new right, the check's job reading and deleting the mail in this inbox.
# The role trusts one workflow file, .github/workflows/family-deletion-check.yml on dolphin-labs' `main`. That file is not
# there yet, so until it lands no job can assume the role, and whatever Family sends here is deleted after a day.

variable "family_stage_test_inbox_enabled" {
  type        = bool
  default     = true
  description = "Provision Family staging's test inbox (dolphin-labs-hq/dolphin-labs#8360). The owner agreed to it."
}

locals {
  family_stage_test_inbox = {
    enabled     = var.family_stage_test_inbox_enabled && var.enable_dev_staging
    domain      = "family-test.${local.dolphin_labs_domain}"
    environment = "family-stage-test-inbox"
    sender      = "${local.family_email_sender.from_local_part}@${local.family_email_sender.domain}"
  }
}

module "family_stage_test_inbox" {
  source = "./modules/family-test-inbox"
  count  = local.family_stage_test_inbox.enabled ? 1 : 0
  providers = {
    aws = aws.staging # the dev-staging account: see the top of this file
  }
  account_id   = aws_organizations_account.dev_staging[0].id
  region       = var.aws_region
  name         = "family-stage-test-inbox"
  zone_id      = var.dolphin_zone_id
  domain       = local.family_stage_test_inbox.domain
  sender       = local.family_stage_test_inbox.sender
  alarm_topics = [aws_sns_topic.cost_alerts.arn] # the owner's alerts; its policy admits these alarms (cost-alerts.tf)
  reader = {
    oidc_provider_arn = aws_iam_openid_connect_provider.github_staging.arn # the account has one for GitHub
    subject           = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:${local.family_stage_test_inbox.environment}"
    workflow          = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-deletion-check.yml@refs/heads/main"
  }
}

# The recipient's verification in Family's staging account, and nothing more: see the top of this file.
resource "aws_sesv2_email_identity" "family_stage_test_inbox_recipient" {
  count          = local.family_stage_test_inbox.enabled ? 1 : 0
  provider       = aws.family
  email_identity = local.family_stage_test_inbox.domain
}

resource "aws_sesv2_email_identity_policy" "family_stage_test_inbox_no_sending" {
  count          = local.family_stage_test_inbox.enabled ? 1 : 0
  provider       = aws.family
  email_identity = aws_sesv2_email_identity.family_stage_test_inbox_recipient[0].email_identity
  policy_name    = "nothing-sends-from-it"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "NothingSendsFromIt"
      Effect    = "Deny"
      Principal = { AWS = "arn:aws:iam::${module.family_account.account_id}:root" } # the whole account
      Action    = ["ses:SendEmail", "ses:SendRawEmail", "ses:SendTemplatedEmail", "ses:SendBulkTemplatedEmail"]
      Resource  = aws_sesv2_email_identity.family_stage_test_inbox_recipient[0].arn
      # Every From but Family's sending domain, and a send that states none. SES also asks this identity about mail sent
      # TO it, whose From is Family's sender: that must go on.
      Condition = { StringNotLike = { "ses:FromAddress" = "*@${local.family_email_sender.domain}" } }
    }]
  })
}

# count, not for_each: the three tokens are known only once the identity exists.
resource "cloudflare_dns_record" "family_stage_test_inbox_recipient_dkim" {
  count   = local.family_stage_test_inbox.enabled ? 3 : 0
  zone_id = var.dolphin_zone_id
  name    = "${aws_sesv2_email_identity.family_stage_test_inbox_recipient[0].dkim_signing_attributes[0].tokens[count.index]}._domainkey.${local.family_stage_test_inbox.domain}"
  type    = "CNAME"
  content = "${aws_sesv2_email_identity.family_stage_test_inbox_recipient[0].dkim_signing_attributes[0].tokens[count.index]}.dkim.amazonses.com"
  proxied = false
  ttl     = 1
  comment = "Verifies the test inbox's domain as a recipient in Family staging; family-stage-test-inbox.tf"
}

# The reader has one job in one bucket, and its boundary refuses everything else. A management call it makes in the
# bucket's region, refused ones too, reaches the owner's security alerts by the way the account's other events go
# (security-monitoring.tf), so that somebody hears of it being tried. GetCallerIdentity is what signing in does.
resource "aws_cloudwatch_event_rule" "family_stage_test_inbox_reader" {
  count       = local.family_stage_test_inbox.enabled ? 1 : 0
  provider    = aws.staging
  name        = "security-forward-family-test-inbox"
  description = "The test inbox's reader made a management call"
  event_pattern = jsonencode({
    detail-type = ["AWS API Call via CloudTrail"]
    detail = {
      userIdentity = { sessionContext = { sessionIssuer = { arn = [module.family_stage_test_inbox[0].reader_role_arn] } } }
      eventName    = [{ anything-but = ["GetCallerIdentity"] }]
    }
  })
  state = "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS" # reads too
}

resource "aws_cloudwatch_event_target" "family_stage_test_inbox_reader" {
  count     = local.family_stage_test_inbox.enabled ? 1 : 0
  provider  = aws.staging
  rule      = aws_cloudwatch_event_rule.family_stage_test_inbox_reader[0].name
  target_id = "central-security-alerts"
  arn       = aws_cloudwatch_event_bus.security_alerts.arn
  role_arn  = aws_iam_role.security_forward_staging.arn
}

# An environment of its own, for main alone, so that no other job can ask for the role.
resource "github_repository_environment" "family_stage_test_inbox" {
  count             = local.family_stage_test_inbox.enabled ? 1 : 0
  provider          = github.dolphin_labs_ci
  repository        = local.dolphin_labs_ci_repository
  environment       = local.family_stage_test_inbox.environment
  can_admins_bypass = true # as family-stage-github.tf: the branch policy is what holds
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "family_stage_test_inbox_main" {
  count          = local.family_stage_test_inbox.enabled ? 1 : 0
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.family_stage_test_inbox[0].environment
  branch_pattern = "main"
}

resource "github_actions_environment_variable" "family_stage_test_inbox" {
  for_each = local.family_stage_test_inbox.enabled ? {
    FAMILY_TEST_INBOX_ROLE_ARN = module.family_stage_test_inbox[0].reader_role_arn
    FAMILY_TEST_INBOX_BUCKET   = module.family_stage_test_inbox[0].bucket
    FAMILY_TEST_INBOX_DOMAIN   = local.family_stage_test_inbox.domain
    FAMILY_TEST_INBOX_SENDER   = local.family_stage_test_inbox.sender
  } : {}
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.family_stage_test_inbox[0].environment
  variable_name = each.key
  value         = each.value

  depends_on = [github_repository_environment_deployment_policy.family_stage_test_inbox_main]
}
