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

# Only the secret container is managed here. The owner supplies its value separately.
resource "aws_secretsmanager_secret" "ledger_key" {
  count                   = var.ledger_name == null ? 0 : 1
  name                    = "family-backup/erasure-ledger-hmac"
  recovery_window_in_days = 30

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_iam_role" "ledger_writer" {
  count = var.ledger_name == null ? 0 : 1
  name  = "family-backup-ledger-writer"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = local.production_root }
      Action    = "sts:AssumeRole"
      Condition = { ArnEquals = {
        "aws:PrincipalArn" = "arn:aws:iam::${var.production_account_id}:role/family-prod-task"
      } }
    }]
  })
}

resource "aws_iam_role_policy" "ledger_writer" {
  count = var.ledger_name == null ? 0 : 1
  name  = "family-erasure-ledger-put"
  role  = aws_iam_role.ledger_writer[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "dynamodb:PutItem"
        Resource = aws_dynamodb_table.ledger[0].arn
        Condition = {
          "ForAllValues:StringEquals" = {
            "dynamodb:Attributes" = ["entryId", "subjectHash", "kind", "state", "recordedAt", "createdAt", "expiresAt"]
          }
          Null                 = { "dynamodb:Attributes" = "false" }
          StringEqualsIfExists = { "dynamodb:ReturnValues" = "NONE" }
        }
      },
      {
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = aws_secretsmanager_secret.ledger_key[0].arn
      },
    ]
  })
}
