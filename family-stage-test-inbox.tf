# family-stage-test-inbox.tf
#
# The mailbox that lets a check on staging see a real account deletion through to its end, with throwaway accounts that sign
# in as anyone does (dolphin-labs-hq/dolphin-labs#8360, a condition for production's first household:
# dolphin-labs-hq/dolphin-labs#8192). What it holds and who may read it: modules/family-test-inbox.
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
    domain      = "family-test.${local.dolphin_labs_domain}"
    environment = "family-stage-test-inbox"
    sender      = "${local.family_email_sender.from_local_part}@${local.family_email_sender.domain}"
  }
}

module "family_stage_test_inbox" {
  source = "./modules/family-test-inbox"
  count  = var.family_stage_test_inbox_enabled ? 1 : 0
  providers = {
    aws = aws.family
  }
  account_id = module.family_account.account_id
  region     = var.aws_region
  name       = "family-stage-test-inbox"
  zone_id    = var.dolphin_zone_id
  domain     = local.family_stage_test_inbox.domain
  sender     = local.family_stage_test_inbox.sender
  # amazonses.com's SPF record on 2026-12-24.
  ses_ranges = [
    "199.255.192.0/22", "199.127.232.0/22", "54.240.0.0/18", "69.169.224.0/20", "23.249.208.0/20", "23.251.224.0/19",
    "76.223.176.0/20", "54.240.64.0/18", "76.223.128.0/19", "216.221.160.0/19", "206.55.144.0/20", "24.110.64.0/18",
    "98.77.0.0/16",
  ]
  alarm_topics = module.family_staging_alerts[*].ingress_topic_arn # the owner's way to hear of staging's alarms
  reader = {
    oidc_provider_arn = aws_iam_openid_connect_provider.family_github.arn
    subject           = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:${local.family_stage_test_inbox.environment}"
    workflow          = "dolphin-labs-hq/dolphin-labs/.github/workflows/family-deletion-check.yml@refs/heads/main"
  }
}

# An environment of its own, for main alone, so that no other job can ask for the role.
resource "github_repository_environment" "family_stage_test_inbox" {
  count             = var.family_stage_test_inbox_enabled ? 1 : 0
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
  count          = var.family_stage_test_inbox_enabled ? 1 : 0
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.family_stage_test_inbox[0].environment
  branch_pattern = "main"
}

resource "github_actions_environment_variable" "family_stage_test_inbox" {
  for_each = var.family_stage_test_inbox_enabled ? {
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
