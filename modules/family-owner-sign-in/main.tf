# The owner's own sign-in for the steps of a restore that are theirs alone (dolphin-labs docs/family/OWNER-STEPS.md, private). A plain user of
# the account that runs the restores, with hardware keys: AWS checks one when a role is chosen, and the roles ask for that. One user on
# staging, to try the way; for production a second one, with a key that is put away.
#
# Terraform makes neither a password nor a key, and nobody but the owner does: both are made on AWS's website, by hand, and the state never
# holds one. Then the rule goes on, which from then on refuses every change of them, this module's own included.

data "aws_caller_identity" "there" {
  provider = aws.there
}

resource "aws_iam_user" "owner" {
  for_each      = local.names
  provider      = aws.there
  name          = each.value
  force_destroy = false # a user with a password or a key isn't taken away by an apply
  tags          = { Purpose = local.prefix, Managed = "terraform" }
  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.there.account_id == var.account_id && startswith(data.aws_caller_identity.there.arn, "arn:aws:sts::${var.account_id}:assumed-role/${element(split("/", var.admin_role_arn), 1)}/")
      error_message = "aws.there must apply as admin_role_arn, in account_id."
    }
  }
}

resource "aws_iam_role" "mend" {
  provider             = aws.there
  name                 = local.mend_role
  description          = "${var.name}: the owner sets the passwords and hardware keys of their own sign-in, and mends them (ejc3/aws modules/family-owner-sign-in)."
  max_session_duration = 3600
  assume_role_policy   = local.mend_trust
  tags                 = { Purpose = local.prefix, Managed = "terraform" }
}

resource "aws_iam_role_policy" "mend" {
  provider = aws.there
  name     = "passwords-and-keys"
  role     = aws_iam_role.mend.id
  policy   = local.mend_policy
}

resource "aws_iam_user_policy" "owner" {
  for_each = local.names
  provider = aws.there
  name     = "choose-a-role"
  user     = aws_iam_user.owner[each.key].name
  policy   = local.user_policy
}

# The owner may not change a password that runs out. One policy an account, and there is no other in it.
resource "aws_iam_account_password_policy" "there" {
  provider                       = aws.there
  minimum_password_length        = 14
  require_uppercase_characters   = true
  require_lowercase_characters   = true
  require_numbers                = true
  require_symbols                = true
  password_reuse_prevention      = 24
  max_password_age               = 0
  hard_expiry                    = false
  allow_users_to_change_password = false
}

# AWS takes ten of these rules on an account at most, and more can't be asked for.
data "aws_organizations_policies_for_target" "there" {
  target_id = var.account_id
  filter    = "SERVICE_CONTROL_POLICY"
}

resource "aws_organizations_policy" "rule" {
  name        = "${local.prefix}-sign-in"
  description = "${var.name}: nobody changes the owner's sign-in for restores (ejc3/aws modules/family-owner-sign-in)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.rule
}

resource "aws_organizations_policy_attachment" "rule" {
  count      = var.rule_on ? 1 : 0
  policy_id  = aws_organizations_policy.rule.id
  target_id  = var.account_id
  depends_on = [aws_iam_user.owner, aws_iam_user_policy.owner, aws_iam_account_password_policy.there]
  lifecycle {
    precondition {
      condition     = var.any_level_until == null
      error_message = "A key of any level may still be registered, or could be until a moment ago. That setting is emptied first, and the check runs once more after it."
    }
    precondition {
      # Taken off by hand it isn't put back by an apply, which could be in the middle of the owner's mending. It stops instead, and nothing is applied until it's back.
      condition     = var.attach || contains(data.aws_organizations_policies_for_target.there.ids, aws_organizations_policy.rule.id)
      error_message = "The owner's rule is off. Is the owner mending the sign-in? Nothing is applied until the owner has put it back. If nobody is mending, somebody took it off: ask the owner. A reviewed change puts it on with attach = true."
    }
    precondition {
      condition     = contains(data.aws_organizations_policies_for_target.there.ids, aws_organizations_policy.rule.id) || length(data.aws_organizations_policies_for_target.there.ids) < 10
      error_message = "This account has ten rules already, and AWS takes no eleventh. Put two into one, or one on the unit above it."
    }
    precondition {
      condition     = alltrue([for who, how_many in var.how_many : length(var.keys[who]) == how_many])
      error_message = "Not before every sign-in has as many hardware keys as how_many says: the rule refuses to register any."
    }
  }
}

# For the daily look from outside: it reads what these users and roles have, and nothing else.
resource "aws_iam_role" "look" {
  provider = aws.there
  name     = "${local.prefix}-look"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { AWS = var.look_by }, Action = "sts:AssumeRole" }]
  })
  tags = { Purpose = local.prefix, Managed = "terraform" }
}

resource "aws_iam_role_policy" "look" {
  provider = aws.there
  name     = "read-the-owners-sign-in"
  role     = aws_iam_role.look.id
  policy   = local.look_policy
}
