# What opens the copies of one Family environment's keys (dolphin-labs docs/family/KEY-COPIES.md, "The recovery key"): an RSA key
# whose public half the identity service seals each copy to, and the one role that may open them, for an hour at a time and
# only with an approval.
#
# Whoever can use this key and read the bucket can read every family. So nobody has standing use, and two organization rules,
# set from the management account, keep the key, its roles and the approval function as they are, against this account's own
# administrators and root user and against the role this repository applies with. README, "Family recovery key", lists what an
# administrator can't do any more, and how a reviewed change lifts it.

data "aws_caller_identity" "copies" {
  provider = aws.copies
}
data "aws_region" "copies" {
  provider = aws.copies
}

locals {
  tags    = { Purpose = local.prefix, Managed = "terraform" }
  key_arn = aws_kms_key.recovery.arn
  # Apart from the policies below: those name the key, and the key's own policy needs the roles first.
  trusts = {
    restore  = { by = local.restore_trust, says = "opens the copies of the identity service's keys, for an hour, with an approval" }
    operator = { by = local.person_trust, says = "a person on an administration machine approves a restore" }
    key_end  = { by = local.person_trust, says = "a person on an administration machine asks for the recovery key's end, 30 days ahead" }
  }
  role_policies = {
    restore  = local.restore_policy
    approver = local.approver_policy
    operator = local.operator_policy
    key_end  = local.key_end_policy
  }
}

# ------------------------------------------------------------------------------------------ the roles
# The restore's role trusts the function's, so that one exists first.
resource "aws_iam_role" "approver" {
  provider             = aws.copies
  name                 = local.roles.approver
  description          = "${var.name}: the approval function, the only one that hands out a restore's session (ejc3/aws modules/family-recovery-key)."
  max_session_duration = 3600
  assume_role_policy   = local.approver_trust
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
  depends_on           = [aws_iam_role.approver]
}

resource "aws_iam_role_policy" "all" {
  provider = aws.copies
  for_each = local.role_policies
  name     = "all-it-may"
  role     = each.key == "approver" ? aws_iam_role.approver.id : aws_iam_role.taken[each.key].id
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

resource "aws_kms_alias" "recovery" {
  provider      = aws.copies
  name          = "alias/${local.prefix}"
  target_key_id = aws_kms_key.recovery.key_id
}

data "aws_kms_public_key" "recovery" {
  provider = aws.copies
  key_id   = aws_kms_key.recovery.arn
}

# ------------------------------------------------------------------------------------------ the approvals
resource "aws_dynamodb_table" "approvals" {
  provider                    = aws.copies
  name                        = "${local.prefix}-approvals"
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = "id"
  deletion_protection_enabled = true
  tags                        = local.tags
  attribute {
    name = "id"
    type = "S"
  }
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_dynamodb_resource_policy" "approvals" {
  provider     = aws.copies
  resource_arn = aws_dynamodb_table.approvals.arn
  policy       = local.table_policy
  depends_on   = [aws_iam_role.approver]
}

resource "aws_cloudwatch_log_group" "approver" {
  provider          = aws.copies
  name              = "/aws/lambda/${local.prefix}-approver"
  retention_in_days = 365
  tags              = local.tags
}

data "archive_file" "approver" {
  type        = "zip"
  output_path = "${path.root}/.terraform/${local.prefix}-approver.zip"
  source {
    filename = "approver.py"
    content  = file("${path.module}/approver.py")
  }
}

resource "aws_lambda_function" "approver" {
  provider         = aws.copies
  function_name    = "${local.prefix}-approver"
  role             = aws_iam_role.approver.arn
  runtime          = "python3.13"
  handler          = "approver.handler"
  architectures    = ["arm64"]
  memory_size      = 256
  timeout          = 30
  filename         = data.archive_file.approver.output_path
  source_code_hash = data.archive_file.approver.output_base64sha256
  tags             = local.tags
  environment {
    variables = { TABLE = aws_dynamodb_table.approvals.name, RESTORE_ROLE = local.role_arns.restore }
  }
  depends_on = [aws_cloudwatch_log_group.approver, aws_iam_role_policy.all]
}

# ------------------------------------------------------------------------------------------ the two organization rules
# In the management account, on the environment's account alone. They come last: they refuse even this repository's role to
# change what they protect, so everything they name is there first. For the same reason a later change of any of it takes three
# applies: the rules off, the change, the rules on. In one apply Terraform wouldn't wait for the rules to be gone.
resource "aws_organizations_policy" "guard" {
  name        = "${var.name}-recovery-key-guard"
  description = "${var.name}: nobody in the account changes the recovery key, its roles or the approval function, or uses it without an approval (ejc3/aws modules/family-recovery-key)."
  type        = "SERVICE_CONTROL_POLICY"
  content     = local.inside_rule
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = length(local.inside_rule) <= 5120
      error_message = "The recovery key's guard must stay under this module's 5,120-character cap (Organizations allows 10,240)."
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
    aws_dynamodb_resource_policy.approvals,
    aws_iam_role_policy.all,
    aws_kms_alias.recovery,
    aws_lambda_function.approver,
  ]
  lifecycle {
    precondition {
      condition     = var.opened_key == aws_kms_key.recovery.key_id
      error_message = "Not before a copy was opened with this very key: opened_key is not its id."
    }
  }
}
