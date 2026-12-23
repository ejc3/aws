# Staging's erasure ledger (dolphin-labs docs/family/PRODUCTION.md, "The erasure ledger"): what a restore of Family's
# database from a backup has to do again, such as deleting a household that was deleted since. Production's is in the
# backup account (modules/family-backup/ledger.tf). Staging's is in Family's own account, beside the database it is for:
# it holds no real household, and is there to prove the writing, the replay and the restore before production has any.
#
# Family's API writes it with its task role, which dolphin-labs gives PutItem and GetItem on this table alone once it is
# told the ARN below. An entry is a number, a kind of change, a random id and times: no name, address or birthday.

resource "aws_dynamodb_table" "family_stage_ledger" {
  provider                    = aws.family
  name                        = "family-stage-erasure"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "entryId"
  deletion_protection_enabled = true
  attribute {
    name = "entryId"
    type = "S"
  }
  # An entry ends after 90 days, longer than any copy of the database is kept.
  ttl {
    attribute_name = "expiresAt"
    enabled        = true
  }
  point_in_time_recovery {
    enabled = true
  }
  lifecycle {
    prevent_destroy = true
  }
}

# Whatever a role in the account may do: only the API's task adds an entry, and nobody changes or deletes one (DynamoDB
# ends it by itself). Reading is by the reader's own policy.
resource "aws_dynamodb_resource_policy" "family_stage_ledger" {
  provider     = aws.family
  resource_arn = aws_dynamodb_table.family_stage_ledger.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NobodyChangesAnEntry"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem", "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate", "dynamodb:PartiQLDelete"]
        Resource  = aws_dynamodb_table.family_stage_ledger.arn
      },
      {
        Sid       = "OnlyTheApiAdds"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:PutItem"
        Resource  = aws_dynamodb_table.family_stage_ledger.arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = "arn:aws:iam::${module.family_account.account_id}:role/family-task" } }
      },
    ]
  })
}

output "family_stage_ledger_table_arn" {
  description = "For dolphin-labs apps/family/infra/apps/family, ledger_table_arn (no credentials)"
  value       = aws_dynamodb_table.family_stage_ledger.arn
}
