# Every policy here is built from the module's inputs alone, so scripts/test-family-owner-sign-in.py renders this one block with
# Terraform's own console and checks who may do what, offline. Keep it that way: no resource or data source here.
locals {
  prefix    = "${var.name}-owner"
  names     = { for who in keys(var.keys) : who => who == "everyday" ? local.prefix : "${local.prefix}-${who}" }
  user_arns = { for who, name in local.names : who => "arn:aws:iam::${var.account_id}:user/${name}" }
  role_arns = [for role in var.roles : "arn:aws:iam::${var.account_id}:role/${role}"]
  # How many keys each has, no more and no fewer. On staging one, to try the way.
  count = { for who in keys(var.keys) : who => who == "everyday" && var.name != "family-stage" ? 2 : 1 }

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
        # The roles too, which the restores' own rules also keep: whoever could change one would need no key.
        Sid       = "NorTheRolesThatItTakes"
        Effect    = "Deny"
        NotAction = ["iam:Get*", "iam:List*", "sts:*"]
        Resource  = local.role_arns
      },
      {
        Sid      = "NoSecondFactorIsMadeOrTakenAwayHere"
        Effect   = "Deny"
        Action   = ["iam:CreateVirtualMFADevice", "iam:DeactivateMFADevice", "iam:DeleteVirtualMFADevice", "iam:EnableMFADevice", "iam:ResyncMFADevice"]
        Resource = "*"
      },
      # A password that runs out would lock the owner out, who may not change it.
      { Sid = "NorThePasswordRules", Effect = "Deny", Action = ["iam:DeleteAccountPasswordPolicy", "iam:UpdateAccountPasswordPolicy"], Resource = "*" },
    ]
  })
}
