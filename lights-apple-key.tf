# lights-apple-key.tf
#
# Lights' Apple key (docs/lights/LIGHTS.md in dolphin-labs-hq/dolphin-labs, "Show health"): one .p8 of the owner's Apple
# Developer team, made for the app dev.dolphinlabs.lights, with Apple Push Notifications service and Sign in with Apple.
# Show Health messages to phones are signed with it, and the revocation of a person's Sign in with Apple when they delete
# their data will be, once the Worker has it.
#
#   lights/apple-key   JSON: APPLE_KEY_ID, APPLE_TEAM_ID, APPLE_PRIVATE_KEY (the .p8's PEM text). Apple lets a .p8 be
#                      downloaded once; this is its record.
#
# Terraform owns the container and who reaches it, never a value (none is in state). The value is put by the owner's
# Next.js container session (ct-ejc3), from which the key is made in the developer portal at the owner's word: that
# session may put it and describe it, never read it back. Only administration reads it: the loaders
# scripts/workers-stage-secrets.sh and scripts/workers-prod-secrets.sh, run with `lights`, turn it into the Worker's
# APNS_KEY, APNS_KEY_ID, APNS_TEAM_ID and APNS_TOPIC (scripts/lights-apple-key.py; the topic is the app's bundle id,
# APPLE_BUNDLE_ID in Terraform's container). While it has no value they load without it, and the site keeps messages off.
# Lights' accounts on staging get the private key too, as APPLE_SIGN_IN_KEY (workers-stage-secrets.sh lights-accounts), to revoke with.
#
# One key for both Workers: TestFlight and App Store builds use the same Apple service, and staging has the same app.
#
# Putting the value (the file's text on stdin, never on a command line):
#
#   jq -n --rawfile k AuthKey_<KEY_ID>.p8 --arg id <KEY_ID> --arg team <TEAM_ID> \
#     '{APPLE_KEY_ID: $id, APPLE_TEAM_ID: $team, APPLE_PRIVATE_KEY: $k}' |
#   aws secretsmanager put-secret-value --region us-west-1 --secret-id lights/apple-key --secret-string file:///dev/stdin
#
# then, after the site's own deploy has finished, scripts/workers-stage-secrets.sh lights and
# scripts/workers-prod-secrets.sh lights. The proof: showHealthMessages is "on" in each site's /api/health.
#
# Taking it out: revoke the key in the developer portal, which stops both sites. `wrangler secret bulk` never deletes, so
# also delete the four APNS_ names from both Workers, or /api/health goes on saying "on", and APPLE_SIGN_IN_KEY from lights-accounts-stage.

resource "aws_secretsmanager_secret" "lights_apple_key" {
  name                    = "lights/apple-key"
  description             = "Lights' Apple key for notifications and Sign in with Apple (JSON: APPLE_KEY_ID, APPLE_TEAM_ID, APPLE_PRIVATE_KEY). Value set out of band; see lights-apple-key.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "lights/apple-key", Project = "lights" }
}

locals {
  lights_apple_key_owner_session = "${aws_iam_role.nextjs_dev.unique_id}:ct-ejc3"
}

resource "aws_secretsmanager_secret_policy" "lights_apple_key" {
  secret_arn = aws_secretsmanager_secret.lights_apple_key.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OwnerContainerPutsItAndNeverReadsIt"
        Effect    = "Allow"
        Principal = { AWS = aws_iam_role.nextjs_dev.arn }
        Action    = ["secretsmanager:PutSecretValue", "secretsmanager:DescribeSecret"]
        Resource  = aws_secretsmanager_secret.lights_apple_key.arn
        Condition = { StringEquals = { "aws:userid" = local.lights_apple_key_owner_session } }
      },
      {
        Sid       = "OnlyAdministrationCanRead"
        Effect    = "Deny"
        Principal = "*"
        Action    = "secretsmanager:GetSecretValue"
        Resource  = aws_secretsmanager_secret.lights_apple_key.arn
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
      {
        Sid       = "OnlyAdministrationAndTheOwnerContainerCanChangeIt"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret", "secretsmanager:UpdateSecretVersionStage",
        ]
        Resource = aws_secretsmanager_secret.lights_apple_key.arn
        # The broker assigns ct-ejc3. On rollback to the shared host, only administration is exempt.
        Condition = merge(
          { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } },
          local.nextjs_ct_serving ? { StringNotEquals = { "aws:userid" = local.lights_apple_key_owner_session } } : {},
        )
      },
    ]
  })
}
