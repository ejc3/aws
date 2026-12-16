# runner-repos.tf
#
# Self-hosted runners for repos other than ejc3/fcvm. ejc3/fcvm keeps its own bare-metal
# controller (runner-autoscale.tf) backed by /github-runner/pat. CoderColton/colton-games,
# dolphin-labs-hq/dolphin-labs, dolphin-labs-hq/dolphin-films, dolphin-labs-hq/dolphin-maps,
# ejc3/imagine and ejc3/constellation run on ordinary x86 spot instances via Pattern C
# (runner-app.tf); dolphin-labs-hq/dolphin-labs additionally has an opt-in bare-metal ARM64
# KVM lane ([self-hosted, linux, arm64, kvm, fcvm], bounded by var.dolphin_fcvm_kvm_max_runners)
# on its own repository credential without ever touching /github-runner/pat.
#
# STEP 1 (this file, for now): each repo's controller token. A runner registration token needs
# repo ADMIN, so each repo's owner mints a fine-grained token limited to that one repo with
# Administration RW (register, list, remove runners), Webhooks RW (the workflow_job hook) and
# Actions read-only (the reconcile lists queued runs and their jobs):
#   CoderColton/colton-games       minted by CoderColton (ejc3 has write, not admin there)
#   dolphin-labs-hq/dolphin-labs   minted by ejc3 as org admin
#   dolphin-labs-hq/dolphin-films  minted by ejc3 as org admin (its own token: each is limited
#                                  to one repo, so dolphin-labs' cannot register runners here)
#   dolphin-labs-hq/dolphin-maps   minted by ejc3 as org admin (its own token, likewise)
#   dolphin-labs-hq/dolphin-family minted by ejc3 as org admin (its own token, likewise)
#   ejc3/imagine                   minted by ejc3, Administration RW + Actions read only: its hook
#                                  is made by the administration GitHub App, not with this token.
#                                  Never fcvm's /github-runner/pat, which is limited to ejc3/fcvm.
#   ejc3/constellation             minted by ejc3, the same as ejc3/imagine's (its hook is the administration app's too)
#
# CONTAINER ONLY, deliberately not an SSM parameter. Terraform creates the secret and never a
# version, so it never reads the value and the token cannot land in state. (An
# aws_ssm_parameter with `value` + ignore_changes still refreshes the DECRYPTED value into
# state; /github-runner/pat has that flaw, see GITHUB-RUNNERS.md.) Set the value out of band,
# never on argv:
#   printf %s "$TOKEN" | aws secretsmanager put-secret-value --region us-west-1 \
#     --secret-id github-runner/repo-pat/<owner>/<repo> --secret-string file:///dev/stdin
#
# Only administration and Pattern C's controller (runner_app_lambda) may read it; fcvm's metal controller never does. The runner INSTANCE role has no
# Secrets Manager access at all, so a CI job cannot read it either.
locals {
  runner_extra_repos = ["CoderColton/colton-games", "dolphin-labs-hq/dolphin-labs", "dolphin-labs-hq/dolphin-films", "dolphin-labs-hq/dolphin-maps", "dolphin-labs-hq/dolphin-family", "ejc3/imagine", "ejc3/constellation"]
}

resource "aws_secretsmanager_secret" "github_runner_repo_pat" {
  for_each = var.enable_github_runner ? toset(local.runner_extra_repos) : toset([])

  name                    = "github-runner/repo-pat/${each.value}"
  description             = "Fine-grained GitHub token for ${each.value} only: Administration RW + Webhooks RW + Actions read (runner controller). Set by hand."
  recovery_window_in_days = 7
  tags                    = { Name = "github-runner-repo-pat", Managed = "terraform" }
}

resource "aws_secretsmanager_secret_policy" "github_runner_repo_pat" {
  for_each = aws_secretsmanager_secret.github_runner_repo_pat

  secret_arn = each.value.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndTheRunnerControllerCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = each.value.arn
      Condition = {
        ArnNotLike = {
          # local.games_mp_admin_principals (games-multiplayer.tf) is the account's standard
          # administration set: root, the jumpbox admin role, SSO administrators.
          # github-app-runner (runner-app.tf) is the controller that uses these tokens. fcvm's metal controller
          # (runner_lambda) never reads them: it serves ejc3/fcvm with /github-runner/pat only.
          "aws:PrincipalArn" = concat(local.games_mp_admin_principals, [aws_iam_role.runner_app_lambda[0].arn])
        }
      }
    }]
  })
}
