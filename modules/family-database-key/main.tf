# The key that Family's production database is stored under, with a replica for its copy in the second Region (dolphin-labs
# docs/family/PRODUCTION.md, decision B and "Encryption keys"). It is the database's alone. The key broker's keys refuse every
# grant, and this one exists to give them: RDS works with a key through grants that it makes for whoever creates a database.
#
# It has to be there before the database is. RDS can't change a database's key: it would have to be made again from a copy. And
# whoever ends this key ends the database and every copy of it, so nobody can: the key's policy says so, and a rule from the
# management account says it again, out of reach of the production account's own administrators.

data "aws_caller_identity" "primary" {
  provider = aws.primary
}
data "aws_region" "primary" {
  provider = aws.primary
}
data "aws_caller_identity" "replica" {
  provider = aws.replica
}
data "aws_region" "replica" {
  provider = aws.replica
}

locals {
  tags     = { Purpose = local.name, Managed = "terraform" }
  key_arns = [aws_kms_key.primary.arn, aws_kms_replica_key.replica.arn]
}

resource "aws_kms_key" "primary" {
  provider                           = aws.primary
  description                        = "Family's production database is stored under this key. Never deleted (ejc3/aws modules/family-database-key)."
  multi_region                       = true
  enable_key_rotation                = true
  deletion_window_in_days            = 30
  bypass_policy_lockout_safety_check = false
  policy                             = local.key_policy
  tags                               = local.tags
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_caller_identity.primary.account_id == var.account_id && data.aws_region.primary.region == var.regions.primary
      error_message = "aws.primary must be regions.primary in account_id."
    }
    precondition {
      condition     = strcontains(data.aws_caller_identity.primary.arn, ":assumed-role/${var.admin_role_name}/")
      error_message = "aws.primary must apply as admin_role_name: the key's policy lets nobody else change it."
    }
  }
}

resource "aws_kms_alias" "primary" {
  provider      = aws.primary
  name          = "alias/${local.name}"
  target_key_id = aws_kms_key.primary.key_id
}

resource "aws_kms_replica_key" "replica" {
  provider                           = aws.replica
  description                        = "The copy of Family's production database in this Region is stored under this key. Never deleted (ejc3/aws modules/family-database-key)."
  primary_key_arn                    = aws_kms_key.primary.arn
  deletion_window_in_days            = 30
  bypass_policy_lockout_safety_check = false
  policy                             = local.key_policy
  tags                               = local.tags
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_caller_identity.replica.account_id == var.account_id && data.aws_region.replica.region == var.regions.replica
      error_message = "aws.replica must be regions.replica in account_id."
    }
  }
}

resource "aws_kms_alias" "replica" {
  provider      = aws.replica
  name          = "alias/${local.name}"
  target_key_id = aws_kms_replica_key.replica.key_id
}

resource "aws_organizations_policy" "guard" {
  name        = "family-prod-database-key-guard"
  description = "Family production account: nobody deletes or switches off the key that the database is stored under (ejc3/aws modules/family-database-key)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.guard_policy
  lifecycle { prevent_destroy = true }
}

resource "aws_organizations_policy_attachment" "guard" {
  policy_id = aws_organizations_policy.guard.id
  target_id = var.account_id
  lifecycle { prevent_destroy = true }
}
