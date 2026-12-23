# The Telegram bot's token and the owner's chat for the alarms of one of Family's accounts (modules/family-alerts). Terraform makes the empty
# container, and scripts/family-alerts-secret.sh puts the value in right after the apply. So no plan needs a private value, and none is
# in the state. As family-staging-alerts.tf has it for staging.
terraform {
  required_providers {
    aws = { source = "hashicorp/aws" }
  }
}

variable "account_id" { type = string }
variable "admin_role_name" {
  type        = string
  description = "The role this repository applies with in that account: it alone puts the value in."
}

locals {
  admin  = "arn:aws:iam::${var.account_id}:role/${var.admin_role_name}"
  reader = "arn:aws:iam::${var.account_id}:role/family-alerts-telegram" # modules/family-alerts names it so
}

resource "aws_secretsmanager_secret" "telegram" {
  name                    = "family-alerts/telegram"
  description             = "Family's Telegram bot and the owner's chat (JSON bot_token, chat_id). Value put by scripts/family-alerts-secret.sh."
  recovery_window_in_days = 0 # the script makes the value again at any time, and the name has to be free if the switch goes off and on
}

resource "aws_secretsmanager_secret_policy" "telegram" {
  secret_arn = aws_secretsmanager_secret.telegram.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyTheFunctionAndAdministrationRead"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue"]
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = [local.admin, local.reader] } }
      },
      {
        Sid       = "OnlyAdministrationChanges"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "secretsmanager:DeleteResourcePolicy",
          "secretsmanager:DeleteSecret",
          "secretsmanager:PutResourcePolicy",
          "secretsmanager:PutSecretValue",
          "secretsmanager:UpdateSecret",
          "secretsmanager:UpdateSecretVersionStage",
        ]
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.admin } }
      },
    ]
  })
  block_public_policy = true
}

output "arn" {
  value = aws_secretsmanager_secret.telegram.arn
}
