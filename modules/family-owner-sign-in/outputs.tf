# Whom the roles of a restore let in (modules/family-recovery-key and modules/family-restore-tasks). From the users themselves: a role can't name one that isn't there.
output "people" {
  value = [for who in sort(keys(local.names)) : aws_iam_user.owner[who].arn]
}

# What scripts/family-owner-sign-in-look.py compares with what is there. No key's name is in it, only its SHA-256.
output "expected" {
  value = {
    account = var.account_id
    users   = { for who, name in local.names : name => { keys = var.keys[who], count = local.count[who], policy = local.user_policy } }
    rules = {
      (aws_organizations_policy.registration.name) = local.registration
      (aws_organizations_policy.rule.name)         = local.rule
    }
    # who takes each of the roles, and with what: the look compares it with their trust
    roles = var.roles
  }
}

output "organization_policies" {
  value = { for policy in [aws_organizations_policy.registration, aws_organizations_policy.rule] : policy.id => policy.name }
}
