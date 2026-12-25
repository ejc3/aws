# Whom the roles of a restore let in (modules/family-recovery-key and modules/family-restore-tasks). From the users themselves: a role can't name one that isn't there.
output "people" {
  value = [for who in sort(keys(local.names)) : aws_iam_user.owner[who].arn]
}

# What scripts/family-owner-sign-in-look.py compares with what is there. No key's name is in it, only its SHA-256.
output "expected" {
  value = {
    account = var.account_id
    users   = { for who, name in local.names : name => { keys = var.keys[who], least = local.least[who], policy = local.user_policy } }
    rule    = { name = aws_organizations_policy.rule.name, content = local.rule, on = var.rule_on }
  }
}

output "organization_policies" {
  value = { (aws_organizations_policy.rule.id) = aws_organizations_policy.rule.name }
}
