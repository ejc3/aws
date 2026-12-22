# dolphin-ci-test.tf
#
# The key of a GitHub App made only for testing dolphin-labs' merge queue. The App is installed on one private repository
# of pretend pull requests, never on dolphin-labs, and is not the App the real queue uses.
#
# One JSON secret: app_id, installation_id, private_key. In family/apple-development's shape (family-apple-signing.tf):
# the secret's own policy admits administration and the owner's nextjs-ct container session (ct-ejc3), and refuses the
# metal boxes and every member container. That session also describes it, to see that it exists before a key is made.
# Terraform owns only the container and its policy, never the value.
resource "aws_secretsmanager_secret" "dolphin_ci_test_app" {
  name                    = "dolphin-ci-test/queue-test-app"
  description             = "Test-only GitHub App for the merge queue's test repository (JSON: app_id, installation_id, private_key); value supplied out of band, never in git."
  recovery_window_in_days = 7
  tags                    = { Name = "dolphin-ci-test/queue-test-app", Project = "dolphin-labs" }
}

resource "aws_secretsmanager_secret_policy" "dolphin_ci_test_app" {
  secret_arn = aws_secretsmanager_secret.dolphin_ci_test_app.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OwnerContainerReadSetAndDescribe"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.nextjs_dev.arn }
        Action    = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"]
        Resource  = aws_secretsmanager_secret.dolphin_ci_test_app.arn
        Condition = { StringEquals = { "aws:userid" = local.family_apple_owner_session } }
      },
      {
        Sid       = "OnlyAdministrationAndTheOwnerReadOrSet"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue",
          "secretsmanager:UpdateSecret", "secretsmanager:UpdateSecretVersionStage",
        ]
        Resource = aws_secretsmanager_secret.dolphin_ci_test_app.arn
        # On rollback to the shared host, only administration is exempt.
        Condition = merge(
          { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } },
          local.nextjs_ct_serving ? { StringNotEquals = { "aws:userid" = local.family_apple_owner_session } } : {},
        )
      },
    ]
  })
}
