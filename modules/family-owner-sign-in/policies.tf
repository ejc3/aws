# Every policy here is built from the module's inputs alone, so scripts/test-family-owner-sign-in.py renders this one block with
# Terraform's own console and checks who may do what, offline. Keep it that way: no resource or data source here.
locals {
  prefix    = "${var.name}-owner"
  names     = { for who in keys(var.keys) : who => who == "everyday" ? local.prefix : "${local.prefix}-${who}" }
  user_arns = { for who, name in local.names : who => "arn:aws:iam::${var.account_id}:user/${name}" }
  role_arns = [for role in var.roles : "arn:aws:iam::${var.account_id}:role/${role}"]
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

  # ---------------------------------------------------------------- the owner's way in, to set these up and to mend them
  # In the backup account the administering role lets in the jumpboxes alone. So this is the owner's: with their administrator sign-in of the
  # management account, on AWS's website, and no machine's. It sets the passwords and the keys of these users and nothing else, and while the
  # rule is on it can't do that either. AWS makes the names under aws-reserved, so nobody makes another role with such a name.
  mend_role = "${local.prefix}-mend"
  mend_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "TheOwnersAdministratorSignInAlone"
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${var.management_account_id}:root" }
      Action    = "sts:AssumeRole"
      Condition = { ArnLike = { "aws:PrincipalArn" = [
        "arn:aws:iam::${var.management_account_id}:role/aws-reserved/sso.amazonaws.com/AWSReservedSSO_AdministratorAccess_*",
        "arn:aws:iam::${var.management_account_id}:role/aws-reserved/sso.amazonaws.com/*/AWSReservedSSO_AdministratorAccess_*",
      ] } }
    }]
  })
  mend_actions = ["iam:CreateLoginProfile", "iam:DeactivateMFADevice", "iam:DeleteLoginProfile", "iam:EnableMFADevice", "iam:ResyncMFADevice", "iam:UpdateLoginProfile"]
  mend_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "PasswordsAndKeysOfTheseUsers", Effect = "Allow", Action = local.mend_actions, Resource = values(local.user_arns) },
      { Sid = "LookAtThem", Effect = "Allow", Action = ["iam:Get*", "iam:List*"], Resource = "*" }, # the website lists all before it shows one
      { Sid = "NothingElse", Effect = "Deny", NotAction = concat(local.mend_actions, ["iam:Get*", "iam:List*"]), Resource = "*" },
    ]
  })

  look_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "iam:GetLoginProfile", "iam:GetMFADevice", "iam:GetUser", "iam:GetUserPolicy", "iam:ListAccessKeys", "iam:ListAttachedUserPolicies", "iam:ListGroupsForUser", "iam:ListMFADevices",
          "iam:ListServiceSpecificCredentials", "iam:ListSigningCertificates", "iam:ListSSHPublicKeys", "iam:ListUserPolicies",
        ]
        Resource = values(local.user_arns)
      },
      { Effect = "Allow", Action = ["iam:GetRole", "iam:GetRolePolicy", "iam:ListAttachedRolePolicies", "iam:ListRolePolicies"], Resource = concat(local.role_arns, ["arn:aws:iam::${var.account_id}:role/${local.mend_role}"]) },
      { Effect = "Allow", Action = "iam:ListVirtualMFADevices", Resource = "*" },
    ]
  })
}
