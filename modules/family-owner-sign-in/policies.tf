# Every policy here is built from the module's inputs alone, so scripts/test-family-owner-sign-in.py renders this one block with
# Terraform's own console and checks who may do what, offline. Keep it that way: no resource or data source here.
locals {
  prefix    = "${var.name}-owner"
  names     = { for who in keys(var.keys) : who => who == "everyday" ? local.prefix : "${local.prefix}-${who}" }
  user_arns = { for who, name in local.names : who => "arn:aws:iam::${var.account_id}:user/${name}" }
  role_arns = [for role in var.roles : "arn:aws:iam::${var.account_id}:role/${role}"]
  # how many keys each has to have before the rule goes on. On staging one is enough to try the way.
  least = { for who in keys(var.keys) : who => who == "everyday" && var.name != "family-stage" ? 2 : 1 }

  # It chooses one of its roles, and does nothing else: not even its own password or keys, which the rule below keeps from everybody else too.
  user_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "ChooseARole", Effect = "Allow", Action = "sts:AssumeRole", Resource = local.role_arns },
      { Sid = "NoOtherRole", Effect = "Deny", Action = "sts:AssumeRole", NotResource = local.role_arns },
      { Sid = "NothingElse", Effect = "Deny", NotAction = "sts:AssumeRole", Resource = "*" },
    ]
  })

  # For the account, from outside it, with no exception: the role that applies there and the account's root are refused as well. By what isn't
  # refused, so that a call AWS adds later is.
  rule = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NobodyChangesTheOwnersSignIn"
        Effect    = "Deny"
        NotAction = ["iam:Get*", "iam:List*"]
        Resource  = values(local.user_arns)
      },
      {
        Sid      = "NoSecondFactorIsMadeOrTakenAwayHere"
        Effect   = "Deny"
        Action   = ["iam:CreateVirtualMFADevice", "iam:DeactivateMFADevice", "iam:DeleteVirtualMFADevice", "iam:EnableMFADevice", "iam:ResyncMFADevice"]
        Resource = "*"
      },
    ]
  })
}
