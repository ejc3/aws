# The owner's own sign-in for the steps of a restore that are theirs alone: approving one, starting one, and asking for the end of the key that
# opens the copies (modules/family-owner-sign-in). Staging's first, to try the way with one user. Production's will be the same in the backup
# account, with a second user whose key is put away.
#
# OFF. IN THIS ORDER, each a reviewed change of the block below:
# 1. enabled: the user, which can do nothing yet, since it has neither a password nor a key; the daily look; and the roles of a restore let in
#    that person and no longer a machine. So not in the middle of a restore. If the recovery key's rules are on, by the three applies of family-recovery-key.tf.
#    From then on only a certified hardware key can be registered in that account: no passkey of a browser or a phone, and no app.
# 2. THE OWNER, on AWS's website, with their administrator sign-in, on a device that no program drives: choose the role family-stage-owner-mend in that account, set the password, register the
#    hardware keys. Nobody else does that, and that role does nothing else.
# 3. On the jumpbox: python3 scripts/family-owner-sign-in-look.py before "$(terraform output -json family_owner_sign_in | jq -c .stage)"
#    It prints each key's SHA-256, for keys below, and refuses while a key is missing, or there is anything else: an access key, a virtual second factor, a right.
# 4. THE OWNER signs in once with each key, on the device that is used later, and chooses each of the three roles, with made-up copies alone. Each key: one that was put there by
#    somebody else would show as one too many, or in place of one that doesn't work. Not in a private window, where security keys don't work. Mending is still easy now.
# 5. keys, rule_on and attach together, and attach = false in the next change. Before that the daily look has been seen to reach the owner's phone. From then on nobody changes the user or the three roles, this repository included, and the plan refuses the rule without the keys.
#    If a rehearsal is tried at that time (family-rehearsal.tf), rule_with_a_rehearsal = true with it. The rule keeps the roles as they are, and a rehearsal changes one of them when it comes and
#    when it goes, not during a run. So it ends in three applies, as with the recovery key's rules: rule_on = false; then tried = false; then rule_on = true, with rule_with_a_rehearsal = false.
# 6. THE OWNER signs in once more with EACH key, now that the rule is on, and with the password they set. From now on nobody can have changed either. If one doesn't let them in, the
#    rule comes off and it begins anew. And the three roles once more: choose the role, open the command window, `aws sts get-caller-identity` shows the role; and
#    61 minutes after the sign-in a role can't be chosen any more.
#
# IF AWS REFUSES A NEW KEY because the FIDO Alliance's list has no level for it yet (quite new firmware, say). AWS asks that list once, at the registration, and never again.
# First: another model, or the same one some days later. That loses nothing. If it can't wait, and the maker's page names level 2:
#   a. The owner says so. A reviewed change sets any_level_until to a time at most 24 hours away, and rule_on = false if the last rule is on, as when a stolen key is replaced. Until
#      then the account would also take a passkey that a browser keeps; an app's code stays refused. After it the account refuses again by itself. It needs an apply,
#      so the owner can't do this alone. The daily look tells for as long as it's open.
#   b. The owner registers the key and chooses "security key" in the browser. The check of step 3 names it as one without a level, with its SHA-256.
#      Then, on a device without the owner's Apple or Google account and without their password manager: signing in works with the key in, and doesn't work with it out. A
#      passkey that such an account keeps would work on both.
#   c. The next change empties any_level_until and puts that SHA-256 into uncertified, beside keys. THE CHECK ONCE MORE, since something could have been added until then. Only
#      after that the last rule.
#   On staging see once that the same key goes through before the time and is refused after it.
# What is lost: for that one key AWS doesn't vouch that it's hardware. The owner does, by that try.
#
# IF THE RULE IS TAKEN OFF BY HAND, every plan stops until it's back: an apply never puts it back while the owner may be mending. So the owner can take it off alone,
# in the management account, when the jumpbox is down or not trusted, mend, and put it back. Never delete the user itself: the roles are tied to that very user. Until a
# reviewed change has the new key's SHA-256 in keys, the daily look tells of it.
#
# TO MEND IT, when it is broken: rule_on = false (the owner is told, and daily until it's on again), then 2 to 6 anew for that user, the check of 3 included. A user made
# anew under the same name isn't let in by the roles until they are applied again: AWS ties them to the very user. Try this once on staging, and write down how long it took.
#
# THREE SEPARATE RULES: this one, the recovery key's and the restores' own. The other two keep the roles as they are as well, so mending a key here loosens neither.
#
# COST: nothing for the user and the rule. The look: two alarms, $0.20 a month.
locals {
  family_owner_sign_in = {
    stage = {
      enabled = false
      # Said by the owner: they use it only on a device that no program of ours reaches. Then the approving window shows the code. Otherwise the code goes by mail and
      # to Telegram, and neither may be open on a machine that a program drives.
      clean_device = false
      # Without such a device: true sends the code only to a mailbox that is opened on the owner's own phone and nowhere else. Its address is `family_restore_codes` in the people's secret (people.tf), never here.
      # Telegram and that mailbox tell of everything, and Telegram without the code. Set before the rules go on, since they refuse another address afterwards.
      code_mailbox = false
      # How many hardware keys each sign-in has. The check and the daily look want exactly that. A stolen key: one less here until the new one is there.
      how_many = { everyday = 1 }
      keys     = { everyday = [] } # each hardware key by the SHA-256 of its ARN, from step 3
      # Only for a key that AWS knows no level for: see below.
      any_level_until = null # "2027-01-08T20:00:00Z"
      uncertified     = []
      rule_on         = false
      attach          = false # true in the change that sets rule_on, and false again in the next
      # Whether a rehearsal is tried at the time the rule goes on. The rule keeps what it added, and a plan that changes only one of the two is refused.
      rule_with_a_rehearsal = false
    }
    # Two keys for the everyday sign-in. The spare one comes before the first household that isn't the owner's own: spare = 1, spare = [], by the steps for mending.
    prod = {
      enabled               = false
      clean_device          = false
      code_mailbox          = false # true before the rules go on, in the test phase too: a machine approves then, and the plan refuses the rules without it
      how_many              = { everyday = 2 }
      keys                  = { everyday = [] } # each hardware key by the SHA-256 of its ARN, from step 3
      any_level_until       = null              # "2027-01-08T20:00:00Z"
      uncertified           = []
      rule_on               = false
      attach                = false # true in the change that sets rule_on, and false again in the next
      rule_with_a_rehearsal = false # there is none in production
    }
  }
  # Where a restore's messages go by mail, the code with them.
  family_restore_mail = { for env, owner in local.family_owner_sign_in : env => owner.code_mailbox ? nonsensitive(try(local.people.family_restore_codes, "")) : local.browser_manager_owner }
  # Who takes the roles of a restore. Empty: the administration machine, on staging alone.
  family_owner_people = {
    stage = try(module.family_owner_sign_in_stage["stage"].people, [])
    prod  = try(module.family_owner_sign_in_prod["prod"].people, [])
  }
  family_owner_modules = merge(module.family_owner_sign_in_stage, module.family_owner_sign_in_prod)
  family_owner_looked  = { for env, owner in local.family_owner_sign_in : env => owner if owner.enabled }
}

module "family_owner_sign_in_stage" {
  for_each = { for env, owner in local.family_owner_looked : env => owner if env == "stage" }
  source   = "./modules/family-owner-sign-in"
  providers = {
    aws       = aws # the management account: the rule
    aws.there = aws.family
  }
  name                  = "family-stage"
  account_id            = module.family_account.account_id
  admin_role_arn        = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  management_account_id = data.aws_caller_identity.current.account_id
  look_by               = aws_iam_role.family_owner_look[each.key].arn
  roles                 = ["family-stage-recovery-operator", "family-stage-recovery-key-end", "family-stage-restore-person"]
  keys                  = each.value.keys
  how_many              = each.value.how_many
  rule_on               = each.value.rule_on
  attach                = each.value.attach
  uncertified           = each.value.uncertified
  any_level_until       = each.value.any_level_until
  guardrails            = module.family_account.guardrails
  depends_on            = [module.family_account, aws_organizations_organization.security] # the account's rule admits the user's name first
}

resource "terraform_data" "family_owner_code_mailbox" {
  for_each = { for env, owner in local.family_owner_sign_in : env => owner if owner.code_mailbox && (owner.enabled || local.family_recovery_key[env].enabled) }
  lifecycle {
    precondition {
      condition     = can(regex("^[^[:space:]@]+@[^[:space:]@]+[.][^[:space:]@]+$", local.family_restore_mail[each.key])) && lower(local.family_restore_mail[each.key]) != lower(local.browser_manager_owner)
      error_message = "code_mailbox needs family_restore_codes in the people's secret: one address, and not the owner's usual one, which is open on their computer."
    }
  }
}

resource "terraform_data" "family_owner_gate" {
  for_each = { for env, owner in local.family_owner_looked : env => owner if owner.rule_on }
  lifecycle {
    precondition {
      condition     = each.value.rule_with_a_rehearsal == contains(keys(local.family_rehearsal_tried), each.key)
      error_message = "The rule on the owner's sign-in keeps the restores' roles as they are, and a rehearsal that is tried changes one when it comes and when it goes. So rule_with_a_rehearsal is as tried is, and a rehearsal comes or goes in three applies: rule_on = false, then tried, then rule_on = true again."
    }
  }
}

# Production's, in the backup account, where its restores run. With the place, the store and the recovery key in one change (family-production-restores.tf).
module "family_owner_sign_in_prod" {
  for_each = { for env, owner in local.family_owner_looked : env => owner if env == "prod" }
  source   = "./modules/family-owner-sign-in"
  providers = {
    aws       = aws
    aws.there = aws.family_backup
  }
  name                  = "family-prod"
  account_id            = module.family_backup_account.account_id
  admin_role_arn        = "arn:aws:iam::${module.family_backup_account.account_id}:role/${local.family_production_appliers.bootstrap_role_name}"
  management_account_id = data.aws_caller_identity.current.account_id
  look_by               = aws_iam_role.family_owner_look[each.key].arn
  roles                 = ["family-prod-recovery-operator", "family-prod-recovery-key-end", "family-prod-restore-person"]
  how_many              = each.value.how_many
  keys                  = each.value.keys
  uncertified           = each.value.uncertified
  any_level_until       = each.value.any_level_until
  rule_on               = each.value.rule_on
  attach                = each.value.attach
  guardrails            = module.family_backup_account.guardrails
  depends_on            = [module.family_backup_account, aws_organizations_organization.security]
}

output "family_owner_sign_in" {
  description = "What scripts/family-owner-sign-in-look.py compares with what is there (no credentials)."
  value       = { for env in ["stage", "prod"] : env => try(local.family_owner_modules[env].expected, null) }
}

# ------------------------------------------------------------------------------------------ the daily look, from outside that account
data "archive_file" "family_owner_look" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-owner-sign-in-look.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-owner-sign-in-look.py")
  }
}

resource "aws_iam_role" "family_owner_look" {
  for_each = local.family_owner_looked
  name     = "family-owner-sign-in-look-${each.key}"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "family_owner_look" {
  for_each = local.family_owner_looked
  name     = "look-and-tell"
  role     = aws_iam_role.family_owner_look[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "sts:AssumeRole", Resource = local.family_owner_modules[each.key].look_role },
      { Effect = "Allow", Action = ["organizations:DescribePolicy", "organizations:ListPoliciesForTarget"], Resource = "*" },
      { Effect = "Allow", Action = "sns:Publish", Resource = aws_sns_topic.cost_alerts.arn },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.family_owner_look[each.key].arn}:*" },
    ]
  })
}

resource "aws_cloudwatch_log_group" "family_owner_look" {
  for_each          = local.family_owner_looked
  name              = "/aws/lambda/family-owner-sign-in-look-${each.key}"
  retention_in_days = 30
}

resource "aws_lambda_function" "family_owner_look" {
  for_each         = local.family_owner_looked
  function_name    = "family-owner-sign-in-look-${each.key}"
  role             = aws_iam_role.family_owner_look[each.key].arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 60
  memory_size      = 128
  filename         = data.archive_file.family_owner_look.output_path
  source_code_hash = data.archive_file.family_owner_look.output_base64sha256
  environment {
    variables = {
      EXPECTED = jsonencode(local.family_owner_modules[each.key].expected)
      READER   = local.family_owner_modules[each.key].look_role
      TOPIC    = aws_sns_topic.cost_alerts.arn
      WHERE    = { stage = "Family's staging", prod = "Family" }[each.key]
    }
  }
  depends_on = [aws_iam_role_policy.family_owner_look]
}

resource "aws_cloudwatch_event_rule" "family_owner_look" {
  for_each            = local.family_owner_looked
  name                = "family-owner-sign-in-look-${each.key}"
  description         = "Once a day: is the owner's own sign-in for restores as it was made, and does the rule keep it so?"
  schedule_expression = "cron(30 16 * * ? *)"
}

resource "aws_cloudwatch_event_target" "family_owner_look" {
  for_each = local.family_owner_looked
  rule     = aws_cloudwatch_event_rule.family_owner_look[each.key].name
  arn      = aws_lambda_function.family_owner_look[each.key].arn
}

resource "aws_lambda_permission" "family_owner_look" {
  for_each      = local.family_owner_looked
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_owner_look[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_owner_look[each.key].arn
}

# A look that fails, or that isn't there, would say "all is well" by its silence.
resource "aws_cloudwatch_metric_alarm" "family_owner_look" {
  for_each = { for pair in setproduct(keys(local.family_owner_looked), ["failed", "stopped"]) : "${pair[0]}-${pair[1]}" => { env = pair[0], kind = pair[1] } }

  alarm_name          = "family-owner-sign-in-look-${each.key}"
  alarm_description   = "The daily look at the owner's own sign-in for restores ${each.value.kind == "failed" ? "failed. Its log says why" : "hasn't run for two days"}: /aws/lambda/family-owner-sign-in-look-${each.value.env} (family-owner-sign-in.tf)."
  namespace           = "AWS/Lambda"
  metric_name         = each.value.kind == "failed" ? "Errors" : "Invocations"
  dimensions          = { FunctionName = aws_lambda_function.family_owner_look[each.value.env].function_name }
  statistic           = "Sum"
  period              = each.value.kind == "failed" ? 3600 : 86400
  evaluation_periods  = each.value.kind == "failed" ? 1 : 2
  comparison_operator = each.value.kind == "failed" ? "GreaterThanOrEqualToThreshold" : "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = each.value.kind == "failed" ? "notBreaching" : "breaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
}
