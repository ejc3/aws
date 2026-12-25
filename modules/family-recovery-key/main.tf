# What opens the copies of one Family environment's keys (dolphin-labs docs/family/KEY-COPIES.md, "The recovery key"): an RSA key
# whose public half the identity service seals each copy to, and the one role that may open them. A person approves one named run of
# a restore (approver.py), and another function hands the role's session to that run alone, once and for an hour (handout.py).
#
# Whoever can use this key and read the bucket can read every family. So nobody has standing use, and two organization rules,
# set from the management account, keep the key, its roles and the functions as they are, against this account's own
# administrators and root user and against the role this repository applies with. README, "Family recovery key", lists what an
# administrator can't do any more, and how a reviewed change lifts it.

data "aws_caller_identity" "copies" {
  provider = aws.copies
}
data "aws_region" "copies" {
  provider = aws.copies
}

locals {
  tags             = { Purpose = local.prefix, Managed = "terraform" }
  key_arn          = aws_kms_key.recovery.arn
  practice_key_arn = aws_kms_key.practice.arn
  # Apart from the policies below: those name the key, and the key's own policy needs the roles first.
  trusts = {
    restore  = { by = local.opened_trust, says = "opens the copies of the identity service's keys, for one approved run and an hour" }
    practice = { by = local.restore_trust, says = "opens made-up copies with a made-up key, for one approved run and an hour" }
    operator = { by = local.person_trust, says = "a person on an administration machine approves a restore" }
    key_end  = { by = local.person_trust, says = "a person on an administration machine asks for the recovery key's end, 30 days ahead, or calls it off" }
  }
  role_policies = {
    restore  = local.restore_policy
    approver = local.approver_policy
    handout  = local.handout_policy
    check    = local.check_policy
    practice = local.practice_policy
    phone    = local.phone_policy
    operator = local.operator_policy
    key_end  = local.key_end_policy
  }
  # The program that asks, as both functions compare it, and while there is a rehearsal its own beside it. Neither gets a session for what the other
  # does. "restore" joins the first one's purposes with the rights that a real restore needs.
  programs = merge({ runner = {
    family                                 = var.restores.runner.family
    role                                   = local.runner_role_arn
    containers                             = var.restores.runner.containers
    purposes                               = [for purpose in keys(local.sessions) : purpose if purpose != "rehearsal"]
    } }, { for name, runner in { rehearsal = try(var.rehearsal.runner, null) } : name => {
    family                                 = runner.family
    role                                   = local.rehearsal_role_arn
    containers                             = runner.containers
    purposes                               = ["rehearsal"]
  } if runner != null })
  # Whether Telegram gets the code as well. "no": it's in the mail alone, whose address is then one that only the owner's own phone opens.
  shows_code = var.code_only_by_mail ? "no" : "yes"
  code_to    = var.test_phase.machine_sees_codes && length(var.people) == 0 ? "machine" : var.code_in_window && length(var.people) > 0 ? "person" : "message"
  # What is looser than the design, in words, for the statement that a copy was opened. Empty once the test phase is over.
  loosened = concat(compact([
    length(var.people) == 0 ? "a machine approves and starts a restore" : "",
    var.test_phase.trial_waits_hours < 24 ? "a trial doesn't wait a day" : "",
    local.code_to == "machine" ? "a machine sees the codes" : "",
  ]), var.test_phase.also)
  settings = {
    ENVIRONMENT = { family-stage = "stage", family-prod = "production" }[var.name]
    APPROVALS   = aws_dynamodb_table.table["approvals"].name
    TOPIC       = local.topic_arn
    CLUSTER     = local.cluster_arn
    PROGRAMS    = jsonencode(local.programs)
    TRIAL_WAITS = tostring(var.test_phase.trial_waits_hours * 3600)
  }
  function = {
    approver = {
      files = { "approver.py" = file("${path.module}/approver.py") }
      # A person who approves on a device that no program reaches sees the code there, and nowhere else. Only when that was said: by itself it goes to the owner's mail and phone.
      settings = merge(local.settings, { CODE_TO = local.code_to })
    }
    handout = {
      files = merge(
        { for name in ["handout.py", "caller.py", "approver.py", "check.py"] : name => file("${path.module}/${name}") },
        { for purpose, session in local.sessions : "session-${purpose}.json" => session },
      )
      settings = merge(local.settings, {
        USES          = aws_dynamodb_table.table["uses"].name
        RESTORE_ROLE  = local.role_arns.restore
        PRACTICE_ROLE = local.role_arns.practice
        LOG_GROUP     = aws_cloudwatch_log_group.function["handout"].name
        KEPT_DAYS     = tostring(local.log_days)
        KEY           = local.key_arn
        RULES         = local.rules_name
        PLACE         = jsonencode({ account = var.account_id, region = var.region, subnets = var.restores.subnets, security_groups = var.restores.security_groups })
      })
    }
    phone = {
      files    = { "phone.py" = file("${path.module}/phone.py") }
      settings = { ENVIRONMENT = local.settings.ENVIRONMENT, TOPIC = local.topic_arn, SECRET = local.secret_name, SHOWS_CODE = local.shows_code }
    }
    check = {
      files = { "check.py" = file("${path.module}/check.py") }
      settings = {
        ENVIRONMENT = local.settings.ENVIRONMENT
        ACCOUNT     = var.account_id
        APPROVALS   = aws_dynamodb_table.table["approvals"].name
        USES        = aws_dynamodb_table.table["uses"].name
        KEY         = local.key_arn
        RULES       = local.rules_name
        READY       = local.ready_name
        LOG_GROUP   = aws_cloudwatch_log_group.function["handout"].name
        KEPT_DAYS   = tostring(local.log_days)
        EXPECTED    = var.practised ? "on" : "off" # before that there are no rules to miss
      }
    }
  }
  log_days = 365
  function_says = {
    approver = "writes down what a person approved, and has no way to a session"
    handout  = "hands a restore's session to the one approved run"
    check    = "looks each hour whether the rules on the recovery key hold"
    phone    = "sends the owner's phone what a restore's topic is told"
  }
}

# ------------------------------------------------------------------------------------------ the roles
# The restore's role trusts a function's, so those exist first.
resource "aws_iam_role" "function" {
  provider             = aws.copies
  for_each             = toset(local.functions)
  name                 = local.roles[each.key]
  description          = "${var.name}: the function that ${local.function_says[each.key]} (ejc3/aws modules/family-recovery-key)."
  max_session_duration = 3600
  assume_role_policy   = local.function_trust
  tags                 = local.tags
  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.copies.account_id == var.account_id && data.aws_region.copies.region == var.region
      error_message = "aws.copies must be region in account_id."
    }
    precondition {
      condition     = startswith(data.aws_caller_identity.copies.arn, "arn:aws:sts::${var.account_id}:assumed-role/${element(split("/", var.admin_role_arn), 1)}/")
      error_message = "aws.copies must apply as admin_role_arn."
    }
  }
}

resource "aws_iam_role" "taken" {
  provider             = aws.copies
  for_each             = local.trusts
  name                 = local.roles[each.key]
  description          = "${var.name}: ${each.value.says} (ejc3/aws modules/family-recovery-key)."
  max_session_duration = 3600
  assume_role_policy   = each.value.by
  tags                 = local.tags
  depends_on           = [aws_iam_role.function]
}

resource "aws_iam_role_policy" "all" {
  provider = aws.copies
  for_each = local.role_policies
  name     = "all-it-may"
  role     = contains(local.functions, each.key) ? aws_iam_role.function[each.key].id : aws_iam_role.taken[each.key].id
  policy   = each.value
}

# ------------------------------------------------------------------------------------------ the key
# AWS rotates no key of this kind. A new one is made beside it, and this one is kept until the last copy sealed to it is gone.
resource "aws_kms_key" "recovery" {
  provider                           = aws.copies
  description                        = "${var.name}: opens the copies of the identity service's keys (ejc3/aws modules/family-recovery-key)."
  key_usage                          = "ENCRYPT_DECRYPT"
  customer_master_key_spec           = "RSA_4096"
  deletion_window_in_days            = local.end_waits_days
  is_enabled                         = true
  bypass_policy_lockout_safety_check = false
  policy                             = local.key_policy
  tags                               = local.tags
  # KMS refuses a policy that names a principal that does not exist yet.
  depends_on = [aws_iam_role.taken]
  lifecycle {
    prevent_destroy = true
  }
}

# A key whose end has been asked for looks to Terraform as if it were gone. The next apply, for anything at all, would then make a new
# key, put both rules on that one, and leave the key that the copies are sealed to without them. This fails that plan instead.
resource "terraform_data" "one_key" {
  triggers_replace = aws_kms_key.recovery.arn
  lifecycle {
    prevent_destroy = true
  }
}

# ------------------------------------------------------------------------------------------ the statements about it
# Since when the rules hold, and that the key opened something under them. scripts/family-recovery-key-say.py writes both after looking.
# Whenever the rules go on or off, both begin anew as something that no reader takes: nothing said before counts any longer.
resource "terraform_data" "rules" {
  triggers_replace = var.rules_on
}

resource "aws_ssm_parameter" "statement" {
  provider    = aws.copies
  for_each    = { rules = local.rules_name, ready = local.ready_name }
  name        = each.value
  description = "${var.name}: written by scripts/family-recovery-key-say.py after looking (ejc3/aws README, \"Family recovery key\")."
  type        = "String"
  value       = jsonencode({ v = 1, being = "looked at" })
  tags        = local.tags
  lifecycle {
    ignore_changes       = [value]
    replace_triggered_by = [terraform_data.rules]
  }
}

# ------------------------------------------------------------------------------------------ for practice
# Another key of the same kind and a place with made-up copies. Whoever opens these has opened nothing real. It may go any time.
resource "aws_kms_key" "practice" {
  provider                 = aws.copies
  description              = "${var.name}: opens made-up copies, for practice (ejc3/aws modules/family-recovery-key)."
  key_usage                = "ENCRYPT_DECRYPT"
  customer_master_key_spec = "RSA_4096"
  deletion_window_in_days  = 7
  policy                   = local.practice_key_policy
  tags                     = local.tags
  depends_on               = [aws_iam_role.taken]
}

resource "aws_kms_alias" "practice" {
  provider      = aws.copies
  name          = "alias/${local.prefix}-practice"
  target_key_id = aws_kms_key.practice.key_id
}

data "aws_kms_public_key" "practice" {
  provider = aws.copies
  key_id   = aws_kms_key.practice.arn
}

resource "aws_s3_bucket" "practice" {
  provider      = aws.copies
  bucket        = local.practice_bucket
  force_destroy = true
  tags          = local.tags
}

resource "aws_s3_bucket_versioning" "practice" {
  provider = aws.copies
  bucket   = aws_s3_bucket.practice.id
  versioning_configuration {
    status = "Enabled" # a restore reads versions
  }
}

resource "aws_s3_bucket_public_access_block" "practice" {
  provider                = aws.copies
  bucket                  = aws_s3_bucket.practice.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_policy" "practice" {
  provider = aws.copies
  bucket   = aws_s3_bucket.practice.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyOverTls"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [local.practice_bucket_arn, "${local.practice_bucket_arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
  depends_on = [aws_s3_bucket_public_access_block.practice]
}

resource "aws_kms_alias" "recovery" {
  provider      = aws.copies
  name          = "alias/${local.prefix}"
  target_key_id = aws_kms_key.recovery.key_id
}

data "aws_kms_public_key" "recovery" {
  provider = aws.copies
  key_id   = aws_kms_key.recovery.arn
}

# ------------------------------------------------------------------------------------------ the approvals and their uses
# Each entry is written once. A hand-out is one transaction over both tables: the approval is as it was made, and no use of it is there yet.
resource "aws_dynamodb_table" "table" {
  provider                    = aws.copies
  for_each                    = { approvals = { hash = "about", range = "entry" }, uses = { hash = "id", range = null } }
  name                        = "${local.prefix}-${each.key}"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = each.value.hash
  range_key                   = each.value.range
  deletion_protection_enabled = true
  tags                        = local.tags
  dynamic "attribute" {
    for_each = compact([each.value.hash, each.value.range])
    content {
      name = attribute.value
      type = "S"
    }
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_dynamodb_resource_policy" "table" {
  provider     = aws.copies
  for_each     = local.table_policy
  resource_arn = aws_dynamodb_table.table[each.key].arn
  policy       = each.value
  depends_on   = [aws_iam_role.function]
}

# ------------------------------------------------------------------------------------------ the three functions
resource "aws_secretsmanager_secret" "phone" {
  provider                = aws.copies
  name                    = local.secret_name
  description             = "${var.name}: the Telegram bot and the owner's chat for what is told of a restore (JSON bot_token, chat_id). Value put in by hand (ejc3/aws README, \"Family recovery key\")."
  recovery_window_in_days = 7
  tags                    = local.tags
}

resource "aws_secretsmanager_secret_policy" "phone" {
  provider            = aws.copies
  secret_arn          = aws_secretsmanager_secret.phone.arn
  policy              = local.secret_policy
  block_public_policy = true
  depends_on          = [aws_iam_role.function]
}

resource "aws_lambda_permission" "phone" {
  provider       = aws.copies
  statement_id   = "AllowTheTopic"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.function["phone"].function_name
  principal      = "sns.amazonaws.com"
  source_arn     = local.topic_arn
  source_account = var.account_id
}

resource "aws_sns_topic_subscription" "phone" {
  provider   = aws.copies
  topic_arn  = local.topic_arn
  protocol   = "lambda"
  endpoint   = aws_lambda_function.function["phone"].arn
  depends_on = [aws_lambda_permission.phone]
}

resource "aws_cloudwatch_log_group" "function" {
  provider          = aws.copies
  for_each          = toset(local.functions)
  name              = "/aws/lambda/${local.roles[each.key]}"
  retention_in_days = local.log_days
  tags              = local.tags
}

data "archive_file" "function" {
  for_each    = toset(local.functions)
  type        = "zip"
  output_path = "${path.root}/.terraform/${local.roles[each.key]}.zip"
  dynamic "source" {
    for_each = local.function[each.key].files
    content {
      filename = source.key
      content  = source.value
    }
  }
}

resource "aws_lambda_function" "function" {
  provider         = aws.copies
  for_each         = toset(local.functions)
  function_name    = local.roles[each.key]
  role             = aws_iam_role.function[each.key].arn
  runtime          = "python3.13"
  handler          = "${each.key}.handler"
  architectures    = ["arm64"]
  memory_size      = 256
  timeout          = 60 # a hand-out asks ten things of AWS, and running out after the use is written spends the approval
  filename         = data.archive_file.function[each.key].output_path
  source_code_hash = data.archive_file.function[each.key].output_base64sha256
  tags             = local.tags
  environment {
    variables = local.function[each.key].settings
  }
  depends_on = [aws_cloudwatch_log_group.function, aws_iam_role_policy.all]
}

# ------------------------------------------------------------------------------------------ the two organization rules
# In the management account, on the environment's account alone. They come last: they refuse even this repository's role to
# change what they protect, so everything they name is there first. For the same reason a later change of any of it takes three
# applies: the rules off, the change, the rules on. In one apply Terraform wouldn't wait for the rules to be gone.
resource "aws_organizations_policy" "guard" {
  name        = "${var.name}-recovery-key-guard"
  description = "${var.name}: nobody in the account changes the recovery key, its roles or functions, or uses it without an approval (ejc3/aws modules/family-recovery-key)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.inside_rule
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(local.inside_rule) <= 9728
      error_message = "The recovery key's guard must stay under this module's 9,728-character cap (Organizations allows 10,240)."
    }
  }
}

resource "aws_organizations_policy" "outsiders" {
  name        = "${var.name}-recovery-key-outsiders"
  description = "${var.name}: the same on the recovery key itself, for callers from any account (ejc3/aws modules/family-recovery-key)."
  type        = "RESOURCE_CONTROL_POLICY"
  content     = local.outside_rule
  lifecycle { prevent_destroy = true }
}

resource "aws_organizations_policy_attachment" "rule" {
  for_each  = var.rules_on ? { guard = aws_organizations_policy.guard.id, outsiders = aws_organizations_policy.outsiders.id } : {}
  policy_id = each.value
  target_id = var.account_id
  depends_on = [
    aws_dynamodb_resource_policy.table,
    aws_iam_role_policy.all,
    aws_kms_alias.recovery,
    aws_lambda_function.function,
    aws_cloudwatch_metric_alarm.refused,
    aws_cloudwatch_metric_alarm.held_back,
    aws_cloudwatch_metric_alarm.check,
    aws_cloudwatch_metric_alarm.check_silent,
    aws_ssm_parameter.statement,
    aws_secretsmanager_secret_policy.phone,
    aws_sns_topic_subscription.phone,
    aws_cloudwatch_event_target.check,
    aws_lambda_permission.check,
  ]
  lifecycle {
    precondition {
      condition     = var.practised
      error_message = "Not before the hand-out was practised on made-up copies, each refusal included."
    }
  }
}
