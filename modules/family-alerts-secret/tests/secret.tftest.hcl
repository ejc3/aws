mock_provider "aws" {}

variables {
  account_id      = "111122223333"
  admin_role_name = "ExampleAdministration"
}

run "the_function_reads_it_and_administration_alone_changes_it" {
  command = plan
  assert {
    condition = { for s in jsondecode(aws_secretsmanager_secret_policy.telegram.policy).Statement : s.Sid => [s.Effect, s.Condition.ArnNotEquals["aws:PrincipalArn"]] } == {
      OnlyTheFunctionAndAdministrationRead = ["Deny", ["arn:aws:iam::111122223333:role/ExampleAdministration", "arn:aws:iam::111122223333:role/family-alerts-telegram"]]
      OnlyAdministrationChanges            = ["Deny", "arn:aws:iam::111122223333:role/ExampleAdministration"]
    }
    error_message = "The function reads, the role this repository applies with reads and changes, and nobody else does either."
  }
  assert {
    condition = toset(jsondecode(aws_secretsmanager_secret_policy.telegram.policy).Statement[1].Action) == toset([
      for call in ["DeleteResourcePolicy", "DeleteSecret", "PutResourcePolicy", "PutSecretValue", "UpdateSecret", "UpdateSecretVersionStage"] : "secretsmanager:${call}"
    ])
    error_message = "Nobody else ends it, fills it or changes its rule."
  }
  assert {
    condition     = aws_secretsmanager_secret.telegram.name == "family-alerts/telegram" && aws_secretsmanager_secret.telegram.recovery_window_in_days == 0
    error_message = "The script's name, free again at once when the switch goes off."
  }
}
