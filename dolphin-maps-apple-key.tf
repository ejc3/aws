# dolphin-maps-apple-key.tf
#
# The Apple Push Notifications key of dolphin-labs-hq/dolphin-maps (its docs/ARCHITECTURE.md, "A start from the car"): a tap
# on a paired car screen asks the person's iPhone to start a drive, with a notification the site's Worker signs with it.
#
#   dolphin-maps/apple-key   JSON: APPLE_KEY_ID, APPLE_TEAM_ID, APPLE_PRIVATE_KEY (the .p8's PEM text). Apple lets a .p8 be
#                            downloaded once; this is its record.
#
# The key is made for this app alone: Apple Push Notifications service, environment Production, restricted to the topic
# dev.dolphinlabs.maps. Apple allows a team two unrestricted keys per environment, and those are left alone; a restricted key
# signs for its own topic only. TestFlight and App Store builds use the production service, so both Workers use this one.
#
# Terraform owns the container and who reaches it, never a value (none is in state). The owner makes the key in the developer
# portal; it is put from a metal box (dev-server-role may put it and describe it, never read it back), or by an
# administrator. Only administration reads it: the loaders scripts/workers-stage-secrets.sh and scripts/workers-prod-secrets.sh, run with
# `dolphin-maps`, turn it into the Worker's APNS_KEY, APNS_KEY_ID, APNS_TEAM_ID and APNS_TOPIC (scripts/lights-apple-key.py).
# While it has no value they load without it, and the site offers no start from the car.
#
# Putting the value (the file's text on stdin, never on a command line):
#
#   jq -n --rawfile k AuthKey_<KEY_ID>.p8 --arg id <KEY_ID> --arg team <TEAM_ID> \
#     '{APPLE_KEY_ID: $id, APPLE_TEAM_ID: $team, APPLE_PRIVATE_KEY: $k}' |
#   aws secretsmanager put-secret-value --region us-west-1 --secret-id dolphin-maps/apple-key --secret-string file:///dev/stdin
#
# then, after the site's own deploy has finished, scripts/workers-stage-secrets.sh dolphin-maps and
# scripts/workers-prod-secrets.sh dolphin-maps.
#
# Taking it out: revoke the key in the developer portal, which stops both sites, and delete the four APNS_ names from both
# Workers (`wrangler secret bulk` never deletes), or the car screen goes on offering a start that cannot be sent.

resource "aws_secretsmanager_secret" "dolphin_maps_apple_key" {
  name                    = "dolphin-maps/apple-key"
  description             = "dolphin-maps' Apple Push Notifications key (JSON: APPLE_KEY_ID, APPLE_TEAM_ID, APPLE_PRIVATE_KEY). Value set out of band; see dolphin-maps-apple-key.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "dolphin-maps/apple-key", Project = "dolphin-maps" }
}

# The metal boxes' put is a statement of dev-dolphin-maps-pems (dolphin-maps-loop.tf), as the MusicKit key's is.
resource "aws_secretsmanager_secret_policy" "dolphin_maps_apple_key" {
  secret_arn = aws_secretsmanager_secret.dolphin_maps_apple_key.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.dolphin_maps_apple_key.arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
}
