# Costume Party's internal TestFlight workflow reads the existing App Store Connect key.
# Trust pins the immutable repository, main, workflow and environment independently.
resource "aws_iam_role" "dolphin_labs_costume_testflight" {
  name                 = "dolphin-labs-costume-testflight"
  description          = "Costume TestFlight on dolphin-labs main: read the App Store Connect key"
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
          "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:testflight-costume"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/testflight-costume.yml@refs/heads/main"
        }
      }
    }]
  })
  tags = { Name = "dolphin-labs-costume-testflight", Project = "dolphin-labs" }
}

resource "aws_iam_role_policy_attachment" "dolphin_labs_costume_testflight_read" {
  role       = aws_iam_role.dolphin_labs_costume_testflight.name
  policy_arn = aws_iam_policy.app_store_connect_read.arn
}

# The existing app's identifiers are supplied through administration's private Terraform inputs.
# Until supplied, the workflow refuses to build; no replacement app or Spotify identity is invented.
variable "costume_testflight_bundle_id" {
  description = "Existing Costume Party bundle identifier; null leaves the environment variable unset"
  type        = string
  default     = null
  validation {
    condition     = var.costume_testflight_bundle_id == null || can(regex("^[A-Za-z0-9-]+(\\.[A-Za-z0-9-]+)+$", var.costume_testflight_bundle_id))
    error_message = "Use the existing app's dotted bundle identifier."
  }
}

variable "costume_testflight_spotify_client_id" {
  description = "Existing Costume Party Spotify client identifier; null leaves the environment variable unset"
  type        = string
  default     = null
  validation {
    condition     = var.costume_testflight_spotify_client_id == null || can(regex("^[A-Za-z0-9]{32}$", var.costume_testflight_spotify_client_id))
    error_message = "Use the existing Spotify app's 32-character client identifier."
  }
}

locals {
  costume_testflight_variables = merge(
    {
      COSTUME_TESTFLIGHT_ROLE_ARN = aws_iam_role.dolphin_labs_costume_testflight.arn
      COSTUME_API                 = "https://${local.costume_stage.hostname}"
    },
    var.costume_testflight_bundle_id == null ? {} : { COSTUME_BUNDLE_ID = var.costume_testflight_bundle_id },
    var.costume_testflight_spotify_client_id == null ? {} : { SPOTIFY_CLIENT_ID = var.costume_testflight_spotify_client_id },
  )
}

resource "github_repository_environment" "dolphin_labs_testflight_costume" {
  provider          = github.dolphin_labs_ci
  repository        = local.dolphin_labs_ci_repository
  environment       = "testflight-costume"
  can_admins_bypass = true
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "dolphin_labs_testflight_costume_main" {
  provider       = github.dolphin_labs_ci
  repository     = local.dolphin_labs_ci_repository
  environment    = github_repository_environment.dolphin_labs_testflight_costume.environment
  branch_pattern = "main"
}

resource "github_actions_environment_variable" "dolphin_labs_testflight_costume" {
  for_each      = local.costume_testflight_variables
  provider      = github.dolphin_labs_ci
  repository    = local.dolphin_labs_ci_repository
  environment   = github_repository_environment.dolphin_labs_testflight_costume.environment
  variable_name = each.key
  value         = each.value
}

output "dolphin_labs_costume_testflight" {
  description = "Costume TestFlight environment variables, without credentials"
  value       = local.costume_testflight_variables
}
