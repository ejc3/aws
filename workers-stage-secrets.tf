# workers-stage-secrets.tf
#
# The runtime secrets of the staging Workers (workers-stage.tf), kept in AWS. A Worker's secrets are write-only in
# Cloudflare (nothing can read one back), so the Worker cannot be the record: one Secrets Manager container per site
# holds the whole set as JSON (variable name -> value), and `scripts/workers-stage-secrets.sh SITE` loads it into the
# Worker `<site>-stage`. Rebuilding a Worker, or rotating a value, is: edit the container, run the script.
#
#   workers-stage/imagine   workers-stage/remote-claw   workers-stage/nest-step   workers-stage/colton-games
#   workers-stage/family (one name, made by scripts/family-visitor-key.sh, off: local.family_visitor_key_enabled)
#   workers-stage/family-identity (one to six names, made by scripts/family-identity-stage-key.mjs: family-identity-stage.tf)
#   workers-stage/costume-accounts (two names, made by scripts/costume-accounts-stage-key.mjs, and Google's secret once stored: costume-accounts-stage.tf)
#
# Dolphin's sites (dolphin-labs, dolphin-films, dolphin-maps, lights-accounts) keep theirs in the Dolphin account under the same names
# (dolphin-labs-hq/dolphin-aws, secrets.tf; the first two moved 2026-10-11, step 1 of its docs/secrets-migration.md;
# the others' were made there; scripts/lights-accounts-stage-key.mjs makes what is in lights-accounts'). The loader reads
# them there through OrganizationAccountAccessRole; put a value there the same way, never back in this account.
#
# Terraform owns only the containers and who may read them (administration only: a dev box has no reason to hold
# another site's credentials, and nextjs-dev gives every account sudo). It never reads a value, so none is in state.
# Values are put out of band by an administrator:
#
#   aws secretsmanager put-secret-value --region us-west-1 --secret-id workers-stage/<site> \
#     --secret-string file:///dev/stdin < <a 0600 JSON file, or a pipe>
#
# For the Dolphin sites, the same command with a session in the Dolphin account, all inside one subshell
# that stops at the first failure (no session means no write, not a write with this account's credentials) and takes
# the credentials with it when it ends. They are only ever in the environment, never on a command line:
#
#   ( set -e
#     read -r AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN < <(aws sts assume-role \
#       --role-arn arn:aws:iam::<Dolphin account id>:role/OrganizationAccountAccessRole --role-session-name put-value \
#       --query 'Credentials.[AccessKeyId,SecretAccessKey,SessionToken]' --output text)
#     [ -n "$AWS_ACCESS_KEY_ID" ] && [ -n "$AWS_SESSION_TOKEN" ] && [ "$AWS_SESSION_TOKEN" != None ] || exit 1
#     export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN; unset AWS_PROFILE AWS_DEFAULT_PROFILE
#     aws secretsmanager put-secret-value --region us-west-1 --secret-id workers-stage/<site> \
#       --secret-string file:///dev/stdin < <a 0600 JSON file> )
#
# Rolling a Dolphin site back here inside the 7-day recovery window needs the deleted container restored first.
#
# Two exceptions to "Terraform never holds a value": dolphin-maps-stage also gets a key Terraform makes (its moderation user,
# dolphin-maps-moderation.tf), written into a second container of its own, workers-stage/dolphin-maps/terraform in the
# Dolphin account, and dolphin-labs-stage gets FANTASY_ACCESS_AUD, the Access audience of its hostname
# (dolphin-labs-stage-fantasy.tf), and the key of its sync's switches (dolphin-sync-config.tf), in workers-stage/dolphin-labs/terraform there. The loader merges each pair and refuses a
# name in both; the out-of-band containers stay out of state.
#
# The staging copies use NON-production values where the site has them (their own OAuth client, the non-production
# database) and fresh stage-only random secrets where a value only has to be unguessable. Vercel never returns a
# variable of type `sensitive`, so those cannot be copied from there: take them from the real source, or make new ones.

locals {
  workers_stage_secret_sites = toset(["colton-games", "costume-accounts", "family-identity", "imagine", "nest-step", "remote-claw"])

  # Family's staging website: one name, FAMILY_VISITOR_KEY, which scripts/family-visitor-key.sh makes and also gives to Family's API
  # (README.md, "Family staging's visitor key"). Off, there is no container.
  family_visitor_key_enabled      = false
  workers_stage_secret_containers = setunion(local.workers_stage_secret_sites, local.family_visitor_key_enabled ? ["family"] : [])
}

resource "aws_secretsmanager_secret" "workers_stage" {
  for_each = local.workers_stage_secret_containers

  name                    = "workers-stage/${each.key}"
  description             = "Runtime secrets of the ${each.key}-stage Worker (JSON: variable name -> value). Value set out of band and loaded with scripts/workers-stage-secrets.sh; see workers-stage-secrets.tf."
  recovery_window_in_days = 7
  tags                    = { Name = "workers-stage/${each.key}", Project = "workers-stage" }
}

resource "aws_secretsmanager_secret_policy" "workers_stage" {
  for_each = local.workers_stage_secret_containers

  secret_arn = aws_secretsmanager_secret.workers_stage[each.key].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = aws_secretsmanager_secret.workers_stage[each.key].arn
      Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
    }]
  })
}

output "workers_stage_secrets" {
  description = "Secrets Manager names of the staging Workers' runtime secrets (us-west-1). Values are set out of band; load one with scripts/workers-stage-secrets.sh SITE."
  value       = { for site, secret in aws_secretsmanager_secret.workers_stage : site => secret.name }
}
