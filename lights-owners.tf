# lights-owners.tf
#
# Lights is moving to Dolphin Accounts. A table on its site says which account has which old sign-in (dolphin-labs
# apps/lights/web/worker/owners.ts; docs/lights/LIGHTS-SYNC.md, "Which account has which name"), and each change of it is first
# written to a bucket in the Dolphin account, from which alone the table can be made again. dolphin-aws' lights-claims.tf has the
# buckets, one a site. This file is the rest of it, for each site by itself:
#
#   the site    its user (lights-photos-worker-<site>; no new key) adds, reads and lists records under owners/. It replaces
#               none (the bucket refuses that) and removes none.
#   the job     the erasure job (lights-erasure.tf) lists one deleted name's versions and removes them, by a record that the
#               site signed. The bucket refuses it owners/retired/* and owners/begun.json.
#   the key     LIGHTS_OWNERS_KEY, 32 random bytes as lowercase hex, made here ONCE.
#
# S3 asks both accounts: until dolphin-aws names the user and the role too (lights_claims_writers, lights_claims_erasers), what is
# allowed here opens nothing. And the site uses none of it while DOLPHIN_ACCOUNTS is off (dolphin-labs).
#
# THE KEY IS NEVER REPLACED. Every name in the table and every record is made with it. With another one the site answers nobody, and
# without this one the records can't be read. So there is no step to rotate it, prevent_destroy refuses `-replace`, and a site's
# line in local.lights_owners_sites stays once it was applied. prevent_destroy goes with the block it is in: never take the
# blocks below out of this file. It isn't LIGHTS_TOKEN_KEY, which can be replaced.
#   first copy    the site's own container (lights-vision.tf, lights-prod.tf), which its loader gives to the Worker.
#   second copy   the secret lights/<site>/owners, and its replica in the second Region, for administration alone. It is written
#                 before the container. The loaders refuse a key that isn't the one in it. Never in the Dolphin account: whoever had
#                 the records and the key could open them.
# It is in this repository's state too, as every value is that Terraform makes.
#
# ORDER, commands and checks: README, "Lights: whose an old sign-in is". Production has a switch of its own, lights_owners_prod.
#
# Spend: $0.80 a month a site (a secret and its replica).
locals {
  # Production: only after staging's check has passed. Never off again once applied: the plan would destroy the key, and fails.
  lights_owners_prod = false

  # By site: the claims bucket, by the name that dolphin-aws gives it (its output lights_claims).
  lights_owners_sites = {
    for site, on in { stage = true, prod = local.lights_owners_prod } :
    site => "dolphin-lights-claims-${site}-${local.dolphin_account_id}" if on
  }

  # What each site's own container gets: lights-vision.tf merges staging's, lights-prod.tf production's.
  lights_owners_secrets = {
    for site, bucket in local.lights_owners_sites : site => {
      LIGHTS_CLAIMS_BUCKET = bucket
      LIGHTS_OWNERS_KEY    = random_bytes.lights_owners_key[site].hex
    }
  }
}

# ------------------------------------------------------------------------------------------------ who may do what
resource "aws_iam_user_policy" "lights_owners_worker" {
  provider = aws.constellation
  for_each = local.lights_owners_sites
  name     = "owners"
  user     = local.lights_erasure_sites[each.key].user
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "AddAndReadRecords"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject"]
        Resource = "arn:aws:s3:::${each.value}/owners/*"
      },
      {
        Sid       = "ListRecords"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = "arn:aws:s3:::${each.value}"
        Condition = { StringLike = { "s3:prefix" = "owners/*" } }
      },
    ]
  })
}

resource "aws_iam_role_policy" "lights_owners_job" {
  provider = aws.constellation
  for_each = local.lights_owners_sites
  name     = "erase-claims"
  role     = aws_iam_role.lights_erasure[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # One name at a time, never the list of them.
        Sid       = "ListOneNamesVersions"
        Effect    = "Allow"
        Action    = "s3:ListBucketVersions"
        Resource  = "arn:aws:s3:::${each.value}"
        Condition = { StringLike = { "s3:prefix" = "owners/?*/" } }
      },
      {
        Sid      = "RemoveADeletedNamesRecords"
        Effect   = "Allow"
        Action   = "s3:DeleteObjectVersion"
        Resource = "arn:aws:s3:::${each.value}/owners/*"
      },
    ]
  })
}

# ------------------------------------------------------------------------------------------------ the key, and its second copy
resource "random_bytes" "lights_owners_key" {
  for_each = local.lights_owners_sites
  length   = 32

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_secretsmanager_secret" "lights_owners" {
  for_each                = local.lights_owners_sites
  name                    = "lights/${each.key}/owners"
  description             = "The second copy of LIGHTS_OWNERS_KEY of the Worker lights-${each.key}. Never replaced: without it the records of whose an old sign-in is can't be read (ejc3/aws lights-owners.tf)."
  recovery_window_in_days = 30
  tags                    = { Name = "lights/${each.key}/owners", Project = "dolphin-labs-lights", Managed = "ejc3/aws" }

  replica {
    region = local.backup_recovery_region
  }

  lifecycle {
    prevent_destroy = true
  }
}

# Administration only, to read and to change. Secrets Manager keeps the same policy on the replica.
resource "aws_secretsmanager_secret_policy" "lights_owners" {
  for_each            = local.lights_owners_sites
  secret_arn          = aws_secretsmanager_secret.lights_owners[each.key].arn
  block_public_policy = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyAdministrationCanRead"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
        Resource  = "*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
      {
        Sid       = "OnlyAdministrationCanChange"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecret", "secretsmanager:UpdateSecretVersionStage", "secretsmanager:RotateSecret",
          "secretsmanager:DeleteSecret", "secretsmanager:RemoveRegionsFromReplication", "secretsmanager:StopReplicationToReplica",
          "secretsmanager:PutResourcePolicy", "secretsmanager:DeleteResourcePolicy",
        ]
        Resource  = "*"
        Condition = { ArnNotLike = { "aws:PrincipalArn" = local.games_mp_admin_principals } }
      },
    ]
  })
}

resource "aws_secretsmanager_secret_version" "lights_owners" {
  for_each      = local.lights_owners_sites
  secret_id     = aws_secretsmanager_secret.lights_owners[each.key].id
  secret_string = jsonencode({ LIGHTS_OWNERS_KEY = random_bytes.lights_owners_key[each.key].hex })
  depends_on    = [aws_secretsmanager_secret_policy.lights_owners]

  lifecycle {
    prevent_destroy = true
  }
}

output "lights_owners" {
  description = "Lights' table of whose an old sign-in is, by site: its records' bucket in the Dolphin account and the secret with the second copy of its key (no values)."
  value       = { for site, bucket in local.lights_owners_sites : site => { bucket = bucket, second_copy = aws_secretsmanager_secret.lights_owners[site].name, replica = local.backup_recovery_region } }
}
