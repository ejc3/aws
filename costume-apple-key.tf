# costume-apple-key.tf
#
# Costume Party's Apple key (dolphin-labs-hq/dolphin-labs docs/IDENTITY-SERVICE.md): one .p8 of the owner's Apple Developer team, with
# Sign in with Apple alone, for the app dev.dolphinlabs.costume. Costume's accounts service signs with it when somebody deletes their
# account, to end the link that Apple keeps between that person and the app. It signs nobody in.
#
#   costume/apple-key   JSON: APPLE_KEY_ID, APPLE_TEAM_ID, APPLE_PRIVATE_KEY (the .p8's PEM text). Apple lets a .p8 be
#                       downloaded once; this is its record.
#
# Terraform owns the container and who reaches it, never a value (none is in state). As with Lights' (lights-apple-key.tf), the value is put
# by the owner's Next.js container session (ct-ejc3), at the owner's word: that session may put it and describe it, never read it back. Only
# administration reads it: scripts/workers-stage-secrets.sh costume-accounts gives the Worker the private key alone, as APPLE_SIGN_IN_KEY
# (scripts/lights-apple-key.py). The two ids are no secrets, and are settings of that service. While there is no value it loads without it,
# and a deletion leaves the link at Apple and says so.
#
# Putting the value (the file's text on stdin, never on a command line):
#
#   jq -n --rawfile k AuthKey_<KEY_ID>.p8 --arg id <KEY_ID> --arg team <TEAM_ID> \
#     '{APPLE_KEY_ID: $id, APPLE_TEAM_ID: $team, APPLE_PRIVATE_KEY: $k}' |
#   aws secretsmanager put-secret-value --region us-west-1 --secret-id costume/apple-key --secret-string file:///dev/stdin
#
# then, while no deploy of the service runs, scripts/workers-stage-secrets.sh costume-accounts.
#
# Taking it out: take the two ids out of dolphin-labs' env.costume and deploy, delete APPLE_SIGN_IN_KEY from costume-accounts-stage
# (`wrangler secret bulk` never deletes), and revoke the key in the developer portal.

resource "aws_secretsmanager_secret" "costume_apple_key" {
  name                    = "costume/apple-key"
  description             = "Costume Party's Sign in with Apple key, which revokes (JSON: APPLE_KEY_ID, APPLE_TEAM_ID, APPLE_PRIVATE_KEY). Value set out of band; see costume-apple-key.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "costume/apple-key", Project = "constellation" }
}

locals {
  costume_apple_key_owner_session = "${aws_iam_role.nextjs_dev.unique_id}:ct-ejc3"
}

resource "aws_secretsmanager_secret_policy" "costume_apple_key" {
  secret_arn = aws_secretsmanager_secret.costume_apple_key.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OwnerContainerPutsItAndNeverReadsIt"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.nextjs_dev.arn }
        Action    = ["secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"]
        Resource  = aws_secretsmanager_secret.costume_apple_key.arn
        Condition = { StringEquals = { "aws:userid" = local.costume_apple_key_owner_session } }
      },
      {
        Sid       = "OnlyAdministrationCanRead"
        Effect    = "Deny"
        Principal = "*"
        Action    = "secretsmanager:GetSecretValue"
        Resource  = aws_secretsmanager_secret.costume_apple_key.arn
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
      {
        Sid       = "OnlyAdministrationAndTheOwnerContainerCanChangeIt"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret", "secretsmanager:UpdateSecretVersionStage",
        ]
        Resource = aws_secretsmanager_secret.costume_apple_key.arn
        # The broker assigns ct-ejc3. On rollback to the shared host, only administration is exempt.
        Condition = merge(
          { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } },
          local.nextjs_ct_serving ? { StringNotEquals = { "aws:userid" = local.costume_apple_key_owner_session } } : {},
        )
      },
    ]
  })
}
