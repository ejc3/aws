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
  depends_on    = [aws_organizations_policy_attachment.registration]
  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.there.account_id == var.account_id && startswith(data.aws_caller_identity.there.arn, "arn:aws:sts::${var.account_id}:assumed-role/${element(split("/", var.admin_role_arn), 1)}/")
      error_message = "aws.there must apply as admin_role_arn, in account_id."
    }
  }
}

resource "aws_iam_user_policy" "owner" {
  for_each = local.names
  provider = aws.there
  name     = "choose-a-role"
  user     = aws_iam_user.owner[each.key].name
  policy   = local.user_policy
}

resource "aws_organizations_policy" "registration" {
  name        = "${local.prefix}-keys"
  description = "${var.name}: only certified hardware keys are registered here, and the owner's sign-in gets no credential for a program (ejc3/aws modules/family-owner-sign-in)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.registration
}

resource "aws_organizations_policy_attachment" "registration" {
  policy_id = aws_organizations_policy.registration.id
  target_id = var.account_id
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
  depends_on = [aws_iam_user.owner, aws_iam_user_policy.owner]
  lifecycle {
    precondition {
      condition     = alltrue([for who, count in local.count : length(var.keys[who]) == count])
      error_message = "Not before every sign-in has its hardware keys: two for the everyday one (one on staging), one for the spare. The rule refuses to register any."
    }
  }
}
