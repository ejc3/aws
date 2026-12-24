# The locks on one Family environment's keys (dolphin-labs docs/family/KEY-COPIES.md, "The lock tables"). Each root and app
# key the identity service stores is encrypted once more under a random lock, and the locks are here and nowhere else: two
# ordinary tables, one a Region, which the service writes itself. Wiping a lock ends its key, whatever Cloudflare still
# keeps, so nothing here may keep a wiped lock: no stream, no point-in-time recovery, no backup, no replica.
#
# They are not a DynamoDB global table: AWS replicates those through a stream that holds old items for a day.

data "aws_caller_identity" "first" {
  provider = aws.first
}
data "aws_region" "first" {
  provider = aws.first
}
data "aws_caller_identity" "second" {
  provider = aws.second
}
data "aws_region" "second" {
  provider = aws.second
}

locals {
  tags                 = { Purpose = local.table_name, Managed = "terraform" }
  admin_session_prefix = "arn:aws:sts::${var.account_id}:assumed-role/${element(split("/", var.admin_role_arn), 1)}/"
}

# The guard names only what the inputs name, so it is attached before the tables and the role exist.
resource "aws_organizations_policy" "guard" {
  name        = "${local.table_name}-guard"
  description = "${var.name}: the locks on the identity service's keys keep no history, and only the service reads or writes one (ejc3/aws modules/family-key-locks)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.guard_policy
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(local.guard_policy) <= 5120
      error_message = "The locks' guard must stay under this module's 5,120-character cap (Organizations allows 10,240)."
    }
  }
}

resource "aws_organizations_policy_attachment" "guard" {
  policy_id = aws_organizations_policy.guard.id
  target_id = var.account_id
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_organizations_policy" "outsiders" {
  name        = "${local.table_name}-outsiders"
  description = "${var.name}: nobody outside the account reaches the lock tables, whatever their own policies say (ejc3/aws modules/family-key-locks)."
  type        = "RESOURCE_CONTROL_POLICY"
  content     = local.outsiders_policy
  lifecycle { prevent_destroy = true }
}

resource "aws_organizations_policy_attachment" "outsiders" {
  policy_id = aws_organizations_policy.outsiders.id
  target_id = var.account_id
  lifecycle { prevent_destroy = true }
}

# Neither block sets point-in-time recovery: it is off unless asked for, and even turning it off is a call the guard
# refuses. The settings are fixed when a table is made: the guard refuses UpdateTable to everyone, so a plan that would change one
# later fails when it is applied. With one table lost, the keys still open by the other, and no new key can be made. With both
# lost, so is every key they lock.
resource "aws_dynamodb_table" "first" {
  provider                    = aws.first
  name                        = local.table_name
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "id"
  deletion_protection_enabled = true
  stream_enabled              = false
  tags                        = local.tags
  attribute {
    name = "id"
    type = "S"
  }
  depends_on = [aws_organizations_policy_attachment.guard, aws_organizations_policy_attachment.outsiders]
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_caller_identity.first.account_id == var.account_id && data.aws_region.first.region == var.regions.first
      error_message = "aws.first must be regions.first in account_id."
    }
    precondition {
      condition     = startswith(data.aws_caller_identity.first.arn, local.admin_session_prefix)
      error_message = "aws.first must apply as admin_role_arn."
    }
  }
}

resource "aws_dynamodb_table" "second" {
  provider                    = aws.second
  name                        = local.table_name
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "id"
  deletion_protection_enabled = true
  stream_enabled              = false
  tags                        = local.tags
  attribute {
    name = "id"
    type = "S"
  }
  depends_on = [aws_organizations_policy_attachment.guard, aws_organizations_policy_attachment.outsiders]
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_caller_identity.second.account_id == var.account_id && data.aws_region.second.region == var.regions.second
      error_message = "aws.second must be regions.second in account_id."
    }
    precondition {
      condition     = startswith(data.aws_caller_identity.second.arn, local.admin_session_prefix)
      error_message = "aws.second must apply as admin_role_arn."
    }
  }
}

resource "aws_dynamodb_resource_policy" "first" {
  provider     = aws.first
  resource_arn = aws_dynamodb_table.first.arn
  policy       = local.table_policies[0]
}

resource "aws_dynamodb_resource_policy" "second" {
  provider     = aws.second
  resource_arn = aws_dynamodb_table.second.arn
  policy       = local.table_policies[1]
}

resource "aws_iam_role" "locks" {
  provider             = aws.first
  name                 = local.role_name
  description          = "${var.name}: the identity service's only path to the locks on its keys, one item at a time (ejc3/aws modules/family-key-locks)."
  max_session_duration = 3600
  assume_role_policy   = local.trust_policy
  tags                 = local.tags
  depends_on           = [aws_organizations_policy_attachment.guard]
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_iam_role_policy" "locks" {
  provider = aws.first
  name     = "one-lock-at-a-time"
  role     = aws_iam_role.locks.id
  policy   = local.role_policy
}
