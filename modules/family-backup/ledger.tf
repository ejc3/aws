# What a restore of Family's database has to do again, such as deleting a household that was deleted since (dolphin-labs docs/family/PRODUCTION.md,
# "The erasure ledger"). Production's API adds an entry from its own account and reads one back. An entry is a number, a kind of change, random ids
# and times: no name, address or birthday, and no hash of one, so there is no key to keep.
resource "aws_dynamodb_table" "ledger" {
  count                       = var.ledger_name == null ? 0 : 1
  name                        = var.ledger_name
  billing_mode                = "PAY_PER_REQUEST"
  deletion_protection_enabled = true
  stream_enabled              = true
  stream_view_type            = "NEW_AND_OLD_IMAGES"

  hash_key = "entryId"
  attribute {
    name = "entryId"
    type = "S"
  }

  ttl {
    attribute_name = "expiresAt"
    enabled        = true
  }

  point_in_time_recovery {
    enabled                 = true
    recovery_period_in_days = 35
  }

  replica {
    region_name                 = var.recovery_region
    consistency_mode            = "EVENTUAL"
    point_in_time_recovery      = true
    deletion_protection_enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }
}

# Who may do what with an entry, whatever a role's own policy says, on both sides:
# - Production's API adds one and reads one by its number, once its own policy says so as well (dolphin-labs, ledger.table_arn).
# - Nobody updates or deletes one. DynamoDB ends each by itself after 90 days.
# - Only the role this repository applies with changes the table, its expiry, its recovery or these policies. So it alone could take them away.
# - A write can replace an entry, and no policy can tell the two apart. The writer refuses that by a condition on every write, with a test. The
#   point-in-time recovery is for a task gone wrong.
# AWS's own replication is never among those refused: a replica that is refused for 20 hours becomes a table of its own, for good.
locals {
  ledger_writer      = "arn:aws:iam::${var.production_account_id}:role/family-prod-task"
  ledger_replication = "arn:aws:iam::${var.backup_account_id}:role/aws-service-role/replication.dynamodb.amazonaws.com/AWSServiceRoleForDynamoDBReplication"
  ledger_arns        = { for region in [var.primary_region, var.recovery_region] : region => "arn:aws:dynamodb:${region}:${var.backup_account_id}:table/${coalesce(var.ledger_name, "none")}" }
  # For each side, and who besides the replication may add there.
  ledger_refusals = { for region, adds in { (var.primary_region) = [local.ledger_writer], (var.recovery_region) = [] } : region => [
    {
      Sid       = "NobodyChangesAnEntry"
      Effect    = "Deny"
      Principal = "*"
      Action = [
        "dynamodb:BatchWriteItem", "dynamodb:BulkPutItems", "dynamodb:DeleteItem", "dynamodb:PartiQLDelete", "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate",
        "dynamodb:UpdateItem", "dynamodb:WriteDataForReplication",
      ]
      Resource  = local.ledger_arns[region]
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = [local.ledger_replication] }, BoolIfExists = { "aws:PrincipalIsAWSService" = "false" } }
    },
    {
      Sid       = "OnlyTheApiAdds"
      Effect    = "Deny"
      Principal = "*"
      Action    = ["dynamodb:PutItem"]
      Resource  = local.ledger_arns[region]
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = concat(adds, [local.ledger_replication]) }, BoolIfExists = { "aws:PrincipalIsAWSService" = "false" } }
    },
    {
      Sid       = "OnlyAReviewedApplyChangesTheTable"
      Effect    = "Deny"
      Principal = "*"
      Action = [
        "dynamodb:DeleteResourcePolicy", "dynamodb:DeleteTable", "dynamodb:DeleteTableReplica", "dynamodb:PutResourcePolicy", "dynamodb:UpdateContinuousBackups",
        "dynamodb:UpdateTable", "dynamodb:UpdateTimeToLive",
      ]
      Resource  = local.ledger_arns[region]
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = [local.backup_bootstrap, local.ledger_replication] }, BoolIfExists = { "aws:PrincipalIsAWSService" = "false" } }
    },
  ] }
}

resource "aws_dynamodb_resource_policy" "ledger" {
  count        = length(aws_dynamodb_table.ledger)
  resource_arn = local.ledger_arns[var.primary_region]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Sid       = "ProductionsApiAddsAndReads"
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${var.production_account_id}:root" }
      Action    = ["dynamodb:GetItem", "dynamodb:PutItem"]
      Resource  = local.ledger_arns[var.primary_region]
      Condition = { ArnEquals = { "aws:PrincipalArn" = local.ledger_writer } }
    }], local.ledger_refusals[var.primary_region])
  })
  depends_on = [aws_dynamodb_table.ledger]
}

resource "aws_dynamodb_resource_policy" "ledger_copy" {
  provider     = aws.backup_recovery
  count        = length(aws_dynamodb_table.ledger)
  resource_arn = local.ledger_arns[var.recovery_region]
  policy       = jsonencode({ Version = "2012-10-17", Statement = local.ledger_refusals[var.recovery_region] })
  depends_on   = [aws_dynamodb_table.ledger]
}
