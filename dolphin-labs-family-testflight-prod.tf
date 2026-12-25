# Family's production build of the iPhone app (dolphin-labs#9007, #10527): the same workflow as staging's
# (dolphin-labs-family-testflight.tf), in an environment of its own with production's addresses, and a role of its own that
# reads the same App Store Connect key and nothing else.
#
# NOTHING BUILDS WITH IT until family_production_build below says "on": testflight-family.yml refuses a production run in its
# first job, before it takes this environment. "on" is the owner's yes, in a pull request of its own.
#   - With "on", staging is no longer built under Family's app id: the next build that TestFlight gives a phone is
#     production's, as an update of the app it has (dolphin-labs docs/family/PRODUCTION.md, "The switch to two apps").
#   - Back to "off": no more production builds are made. A build that is out stays out: App Store Connect ends it.
#
# TRUST: that workflow, on main, in `testflight-family-prod`, and nothing else; line for line the staging role's.
resource "aws_iam_role" "dolphin_labs_family_testflight_prod" {
  name                 = "dolphin-labs-family-testflight-prod"
  description          = "Assumed by dolphin-labs-hq/dolphin-labs testflight-family.yml (main, environment testflight-family-prod) via GitHub OIDC: read the App Store Connect key"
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
          "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:testflight-family-prod"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/testflight-family.yml@refs/heads/main"
        }
      }
    }]
  })
  tags = { Name = "dolphin-labs-family-testflight-prod", Project = "dolphin-labs" }
}

resource "aws_iam_role_policy_attachment" "dolphin_labs_family_testflight_prod_read" {
  role       = aws_iam_role.dolphin_labs_family_testflight_prod.name
  policy_arn = aws_iam_policy.app_store_connect_read.arn
}

locals {
  family_production_build = "off"

  # The addresses that dolphin-labs apps/family/apple/check-server.sh takes for a production build, and no others.
  family_testflight_prod_variables = {
    FAMILY_TESTFLIGHT_ROLE_ARN = aws_iam_role.dolphin_labs_family_testflight_prod.arn
    FAMILY_BUNDLE_ID           = "dev.dolphinlabs.family"
    FAMILY_API                 = "https://family-api.dolphin-labs.dev"
    FAMILY_ZERO_URL            = "https://family-live.dolphin-labs.dev"
    # Where people sign in, and nowhere else.
    FAMILY_DIRECTORY = "https://family-identity.dolphin-labs.dev"
    # For our testers' build, which has the test system as well (testflight-family.yml, server `both`). A build for production
    # alone takes neither. Which of the two comes first where nobody is signed in yet: "real" once production is open.
    FAMILY_TEST_API      = local.family_stage_url
    FAMILY_TEST_ZERO_URL = local.family_stage_url
    FAMILY_FIRST_SYSTEM  = "test"
  }
}

resource "github_repository_environment" "dolphin_labs_testflight_family_prod" {
  provider    = github.dolphin_labs_ci
  repository  = local.dolphin_labs_ci_repository
  environment = "testflight-family-prod"
  # As in staging's: GitHub stores true for a private repository whatever is sent; the branch policy is what holds.
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "dolphin_labs_testflight_family_prod_main" {
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.dolphin_labs_testflight_family_prod.environment
  branch_pattern = "main"
}

resource "github_actions_environment_variable" "dolphin_labs_testflight_family_prod" {
  for_each      = local.family_testflight_prod_variables
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_testflight_family_prod.environment
  variable_name = each.key
  value         = each.value
}

# The switch. A repository variable, since the workflow's first job reads it before it enters any environment.
resource "github_actions_variable" "dolphin_labs_family_production_build" {
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  variable_name = "FAMILY_PRODUCTION_BUILD"
  value         = local.family_production_build
  # It says "on" only once all that such a build needs is there.
  depends_on = [
    github_actions_environment_variable.dolphin_labs_testflight_family_prod,
    github_repository_environment_deployment_policy.dolphin_labs_testflight_family_prod_main,
    aws_iam_role_policy_attachment.dolphin_labs_family_testflight_prod_read,
  ]
}

output "dolphin_labs_family_testflight_prod" {
  description = "Variables of the testflight-family-prod environment in dolphin-labs-hq/dolphin-labs, and the switch (no credentials)"
  value       = merge(local.family_testflight_prod_variables, { FAMILY_PRODUCTION_BUILD = local.family_production_build })
}
