# Whether real households may use Family's identity service on staging: only once a copy of its keys was opened with the recovery key
# under the rules that guard it (family-recovery-key.tf). scripts/family-recovery-key-say.py writes that down after looking, and the
# release of the service (dolphin-labs) reads it before it lets anybody but listed accounts sign in. If it can't be read, nobody else can.
#
# This is the role it reads it with: that one workflow, on main, in its environment, and that one parameter. Off with the key.
locals {
  family_recovery_key_ready = {
    for env, key in module.family_recovery_key_stage : env => "arn:aws:ssm:${var.aws_region}:${module.family_account.account_id}:parameter/infra/family-stage/recovery-key-ready"
  }
}

resource "aws_iam_role" "family_recovery_key_ready" {
  provider             = aws.family
  for_each             = local.family_recovery_key_ready
  name                 = "family-stage-recovery-key-ready"
  description          = "dolphin-labs-hq/dolphin-labs deploy-family-identity.yml (main, environment cloudflare-deploy): reads whether a copy of the keys was opened."
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.family_github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud"              = "sts.amazonaws.com"
          "token.actions.githubusercontent.com:sub"              = "repo:dolphin-labs-hq@316189183/dolphin-labs@1330391842:environment:cloudflare-deploy"
          "token.actions.githubusercontent.com:ref"              = "refs/heads/main"
          "token.actions.githubusercontent.com:job_workflow_ref" = "dolphin-labs-hq/dolphin-labs/.github/workflows/deploy-family-identity.yml@refs/heads/main"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "family_recovery_key_ready" {
  provider = aws.family
  for_each = local.family_recovery_key_ready
  name     = "read-the-statement"
  role     = aws_iam_role.family_recovery_key_ready[each.key].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "ssm:GetParameter", Resource = each.value }]
  })
}

resource "github_actions_environment_variable" "family_recovery_key_ready" {
  provider      = github.dolphin_labs_ci
  for_each      = local.family_recovery_key_ready
  repository    = local.dolphin_labs_ci_repository
  environment   = "cloudflare-deploy"
  variable_name = "FAMILY_RECOVERY_STATEMENT_ROLE_ARN"
  value         = aws_iam_role.family_recovery_key_ready[each.key].arn
}
