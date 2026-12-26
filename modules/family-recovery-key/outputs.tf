# What the identity service pins: the key's ARN and its public half. Neither opens anything.
output "recovery_key" {
  value = {
    arn              = aws_kms_key.recovery.arn
    public_key_pem   = data.aws_kms_public_key.recovery.public_key_pem
    algorithm        = "RSAES_OAEP_SHA_256"
    operator_role    = local.role_arns.operator
    key_end_role     = local.role_arns.key_end
    approver         = local.function_arn.approver
    handout          = local.function_arn.handout # what a restore's task may call (modules/family-restore-tasks)
    account          = var.account_id
    practice         = { arn = aws_kms_key.practice.arn, public_key_pem = data.aws_kms_public_key.practice.public_key_pem, bucket = local.practice_bucket }
    mail_sha256      = nonsensitive(sha256(lower(var.owner_mail)))
    runner           = var.restores.runner.role # the restore's task: who is asking is told by its role's sessions, so nobody else may take it
    code_to          = local.code_to            # whether the approving function shows the code to whoever approves
    shows_code       = local.shows_code
    trial_waits      = local.settings.TRIAL_WAITS
    loosened         = local.loosened
    by_hand_until    = try(var.by_hand.open, false) ? var.by_hand.until : null # an administration machine may take the restore's role until then
    rehearsal_runner = try(var.rehearsal.runner.role, null)
    # each role as reviewed: who may take it and what it may, for the check after the rules go on
    roles      = { for kind, policy in local.role_policies : local.roles[kind] => { trust = contains(local.functions, kind) ? local.function_trust : local.trusts[kind].by, policy = policy } }
    admin_role = var.admin_role_arn
    rules      = { (aws_organizations_policy.guard.name) = local.inside_rule, (aws_organizations_policy.outsiders.name) = local.outside_rule }
    code       = { for f, zip in data.archive_file.function : f => zip.output_base64sha256 } # what scripts/family-recovery-key-check.py and -say.py compare with
  }
}

# family-watch.tf names these to the owner when one is changed. Every organization policy of this module is here.
output "organization_policies" {
  value = { for policy in [aws_organizations_policy.guard, aws_organizations_policy.outsiders] : policy.id => policy.name }
}

# What scripts/family-watch-accounts.py tells the owner everything about, by the names that AWS's records have.
output "watched" {
  value = {
    key   = aws_kms_key.recovery.arn
    roles = { restore = local.roles.restore, operator = local.roles.operator, key_end = local.roles.key_end } # taking one is told
    # Who uses the two functions and the two tables in the ordinary course. Anybody else, and every refused try, is told.
    callers = { (local.roles.approver) = [local.roles.operator], (local.roles.handout) = compact([var.restores.runner.role, try(var.rehearsal.runner.role, null)]) }
    tables  = [for f in local.readers : local.roles[f]]
    # The hourly look and each hand-out ask for this one change, which the rules refuse on purpose.
    look = { roles = [local.roles.check, local.roles.handout], log = "/aws/lambda/${local.roles.handout}", days = local.log_days }
    # what the names of all roles, functions, alarms, schedules, logs, tables and buckets of the two modules begin with
    prefixes = ["${var.name}-key-copies", local.prefix]
  }
}

# What security-monitoring.tf records each use of, a refused one included.
output "recorded" {
  value = { tables = values(local.table_arn), functions = [local.function_arn.approver, local.function_arn.handout] }
}
