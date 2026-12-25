# The rehearsal of a whole restore, on staging: the AWS side of a key directory of its own, with made-up households
# (modules/family-rehearsal). The directory itself is a Worker of dolphin-labs, at an address of its own. Nothing real is in it, no
# role of it reaches anything of staging's, and none of staging's reaches it (scripts/test-family-rehearsal.py tries both ways).
#
# OFF until family_rehearsal is set, and there for four weeks at most. What the restore's own task may do here comes with the
# recovery key (family-recovery-key.tf); filling the directory needs none of that.
#
# ON: first the directory's address answers with its issuer's two documents, which IAM reads when it makes the provider. Then
#   family_rehearsal = { from = "<that day>", until = "<at most 28 days later>" }
# and after the apply, before the directory's next deploy: scripts/family-rehearsal-check.py, with AWS's own simulator.
# THE TRY: tried = true, once the place for restores and the recovery key are there (family-restore-tasks.tf, family-recovery-key.tf). It adds the rehearsal's own
#   task, its records and what its sessions may. Best while the recovery key's rules are off: with them on, both tried = true and tried = false take the three applies
#   of family-recovery-key.tf, and a plan without them is refused. After it, scripts/family-rehearsal-check.py once more.
#   The owner gets a message for it, since the role that opens made-up things may do more from then on.
# THE LOSS IN A TRY: family_rehearsal_copier_shut = [{ from = "2027-01-06T15:20:00Z", until = "2027-01-06T15:50:00Z" }], applied at least half an hour before. From that second on the directory can write neither
#   a copy nor its minute's line, and it can again by itself after the other. A list, so that a practice and the try can stand there together.
# OFF, in this order, each a change of its own:
#   1. aws = "no-sign-in": the provider and the three roles go, so that nobody can sign in by that address any more
#   2. the Worker, and then its address (dolphin-labs and its access here). There the environment comes out of the deploy's check too,
#      or the rules loosened for it stay in the code after everything is gone
#   3. tried = false, if it was true, and then aws = "none": tables, bucket, log and keys go. A key is gone 7 days later; it opens nothing in them and costs nothing
#   4. null: the reminder, the budget and the second table's name in the account's rule go
#
# THE REMINDER, once a day from the day it was to be gone, to the owner by the other alarms' path (cost-alerts: the email, and
# Telegram): what is still there, at AWS and at the address. It deletes nothing, and a day later says it again.
#
# COST by the price list: $1 a month for each of the three keys, by the hour, and cents for the rest: about $3 for the four weeks.
# The budget tells the owner at $5 and at $10, in a sentence of our own that says what to do. IT STOPS NOTHING, and AWS's figures come hours late.

variable "family_rehearsal" {
  type        = object({ from = string, until = string, aws = optional(string, "all"), tried = optional(bool, false) })
  default     = null
  description = "The rehearsal of a whole restore on staging: the day it begins, the day it is to be gone, how much of its AWS side is there (all, no-sign-in, none), and whether the restore's own task and its rights are."
  validation {
    condition     = var.family_rehearsal == null ? true : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}$", var.family_rehearsal.from)) && can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}$", var.family_rehearsal.until))
    error_message = "Both days as 2027-01-31."
  }
  validation {
    condition = var.family_rehearsal == null ? true : try(
      timecmp("${var.family_rehearsal.until}T00:00:00Z", "${var.family_rehearsal.from}T00:00:00Z") > 0 &&
    timecmp("${var.family_rehearsal.until}T00:00:00Z", timeadd("${var.family_rehearsal.from}T00:00:00Z", "672h")) <= 0, false)
    error_message = "A rehearsal ends after it begins, and at most 28 days after."
  }
  validation {
    condition     = var.family_rehearsal == null ? true : contains(["all", "no-sign-in", "none"], var.family_rehearsal.aws)
    error_message = "Its AWS side is all there, there without the sign-in, or not there: all, no-sign-in, none."
  }
}

variable "family_rehearsal_copier_shut" {
  type        = list(object({ from = string, until = string }))
  default     = []
  description = "From when until when the directory can write neither a copy nor its minute's line, in UTC (2027-01-06T15:20:00Z), for half an hour at most each time: the moment of the loss in a try, to the second. Set it at least half an hour before."
  validation {
    condition = alltrue([for shut in var.family_rehearsal_copier_shut : alltrue([for at in [shut.from, shut.until] : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", at))]) &&
    try(timecmp(shut.until, shut.from) > 0 && timecmp(shut.until, timeadd(shut.from, "30m")) <= 0, false)])
    error_message = "Two times in UTC, the second after the first and at most half an hour later."
  }
  validation {
    # A slip in the day, the month or the year.
    condition = var.family_rehearsal == null ? length(var.family_rehearsal_copier_shut) == 0 : alltrue([for shut in var.family_rehearsal_copier_shut :
    try(timecmp(shut.from, "${var.family_rehearsal.from}T00:00:00Z") >= 0 && timecmp(shut.until, "${var.family_rehearsal.until}T00:00:00Z") <= 0, false)])
    error_message = "Each time lies in the days of the rehearsal itself."
  }
  validation {
    condition = length(var.family_rehearsal_copier_shut) <= 4 && alltrue([for i, shut in var.family_rehearsal_copier_shut :
    i == 0 ? true : try(timecmp(shut.from, timeadd(var.family_rehearsal_copier_shut[i - 1].until, "1h")) >= 0, false)])
    error_message = "Four at most, in their order, with an hour between two: half an hour each is meant, and not a day of them."
  }
}

# { from = "2027-01-20T12:00:00Z", until = "2027-01-23T00:00:00Z" }: three days at most.
variable "family_rehearsal_list" {
  type        = object({ from = string, until = string })
  default     = null
  description = "From when until when the task that reads Family's own list out of staging's database (family-stage-restore-list) may write it among the rehearsal's records, in UTC. That one file, once for each restore."
}

# One that has passed can't be refused, or every later plan would fail. So the plan says it.
check "family_rehearsal_copier_shut_lies_ahead" {
  assert {
    condition     = length(var.family_rehearsal_copier_shut) == 0 || anytrue([for shut in var.family_rehearsal_copier_shut : timecmp(shut.from, plantimestamp()) > 0])
    error_message = "All times at which the rehearsal's copier is shut have passed. If a try is still to come, its time is missing or wrong."
  }
}

locals {
  family_rehearsal_host = "family-identity-rehearsal.dolphin-labs.dev"
  # Named here and not read from the module: the account's rule on Regions admits the table before it is made, and until it's gone.
  family_rehearsal_tables = var.family_rehearsal == null ? [] : ["family-stage-rehearsal-key-locks"]
  family_rehearsal_there  = var.family_rehearsal == null ? {} : { stage = var.family_rehearsal }
  # The restore that is tried here: a task of its own (family-restore-tasks.tf) and sessions of its own (family-recovery-key.tf). By name, since they are made after this.
  family_rehearsal_tried = { for k, v in local.family_rehearsal_there : k => { restorer_role = "family-stage-recovery-practice", task_role = "family-stage-restore-rehearsal" } if v.tried && v.aws != "none" }
}

module "family_rehearsal" {
  for_each = { for k, v in local.family_rehearsal_there : k => v if v.aws != "none" }
  source   = "./modules/family-rehearsal"
  providers = {
    aws.first  = aws.family
    aws.second = aws.family_second
  }
  name            = "family-stage"
  account_id      = module.family_account.account_id
  regions         = { first = var.aws_region, second = local.family_recovery_region }
  admin_role_arn  = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
  sign_in         = each.value.aws == "all"
  reader_role_arn = aws_iam_role.family_stage_read.arn
  copier_shut     = var.family_rehearsal_copier_shut
  tried           = lookup(local.family_rehearsal_tried, each.key, null)
  list_writer     = var.family_rehearsal_list == null ? null : merge(var.family_rehearsal_list, { role_arn = "arn:aws:iam::${module.family_account.account_id}:role/family-stage-restore-list" })
  # dolphin-labs services/identity/wrangler.jsonc, env.rehearsal: the same values, changed in both places in one review.
  federation = {
    issuer_url = "https://${local.family_rehearsal_host}/aws-federation"
    audience   = "sts.amazonaws.com"
    subjects   = { broker = "family-identity-rehearsal:key-broker", copier = "family-identity-rehearsal:copier" }
  }
  depends_on = [module.family_account] # the rule on Regions admits the second table first
}

# While the rehearsal is there, the reading role of the owner's own machine (family-stage-operator-roles.tf) may read two things of it, and nothing of staging's own copies or locks:
#   - the minute's lines, which have numbers and no name. In a try somebody has to see within a quarter of an hour which line was the last;
#   - whether a lock's row is there and when it was wiped. The tables' own policy keeps the lock itself from it.
resource "aws_iam_role_policy" "family_rehearsal_minutes" {
  provider = aws.family
  for_each = module.family_rehearsal
  name     = "read-the-rehearsals-minutes"
  role     = aws_iam_role.family_stage_read.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:FilterLogEvents", "logs:GetLogEvents"]
        Resource = "arn:aws:logs:${var.aws_region}:${module.family_account.account_id}:log-group:${each.value.rehearsal.log_group}:*"
      },
      {
        Effect   = "Allow"
        Action   = "dynamodb:GetItem"
        Resource = [for region in split(",", each.value.rehearsal.AWS_LOCKS_REGIONS) : "arn:aws:dynamodb:${region}:${module.family_account.account_id}:table/${each.value.rehearsal.AWS_LOCKS_TABLE}"]
      },
    ]
  })
}

output "family_rehearsal" {
  description = "What the rehearsal's directory is configured with (no credentials)."
  value       = one(values(module.family_rehearsal)[*].rehearsal)
}

output "family_rehearsal_admin_role" {
  description = "The role that scripts/family-rehearsal-check.py looks with."
  value       = "arn:aws:iam::${module.family_account.account_id}:role/OrganizationAccountAccessRole"
}

# ------------------------------------------------------------------------------------------ the reminder
data "archive_file" "family_rehearsal" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-rehearsal.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-rehearsal-reminder.py")
  }
}

resource "aws_iam_role" "family_rehearsal" {
  for_each = local.family_rehearsal_there
  name     = "family-rehearsal-reminder"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy" "family_rehearsal" {
  for_each = local.family_rehearsal_there
  name     = "tell-and-log"
  role     = aws_iam_role.family_rehearsal[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "sns:Publish", Resource = aws_sns_topic.cost_alerts.arn },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.family_rehearsal[each.key].arn}:*" },
    ]
  })
}

resource "aws_cloudwatch_log_group" "family_rehearsal" {
  for_each          = local.family_rehearsal_there
  name              = "/aws/lambda/family-rehearsal-reminder"
  retention_in_days = 30
}

resource "aws_lambda_function" "family_rehearsal" {
  for_each         = local.family_rehearsal_there
  function_name    = "family-rehearsal-reminder"
  role             = aws_iam_role.family_rehearsal[each.key].arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 60
  memory_size      = 128
  filename         = data.archive_file.family_rehearsal.output_path
  source_code_hash = data.archive_file.family_rehearsal.output_base64sha256
  environment {
    variables = { UNTIL = each.value.until, AWS_SIDE = each.value.aws, HOST = local.family_rehearsal_host, TOPIC = aws_sns_topic.cost_alerts.arn }
  }
  depends_on = [aws_iam_role_policy.family_rehearsal]
}

resource "aws_cloudwatch_event_rule" "family_rehearsal" {
  for_each            = local.family_rehearsal_there
  name                = "family-rehearsal-reminder"
  description         = "Once a day: is the rehearsal of Family's restore still there after its day?"
  schedule_expression = "cron(0 17 * * ? *)"
}

resource "aws_cloudwatch_event_target" "family_rehearsal" {
  for_each = local.family_rehearsal_there
  rule     = aws_cloudwatch_event_rule.family_rehearsal[each.key].name
  arn      = aws_lambda_function.family_rehearsal[each.key].arn
}

resource "aws_lambda_permission" "family_rehearsal" {
  for_each      = local.family_rehearsal_there
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_rehearsal[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_rehearsal[each.key].arn
}

# A reminder that fails says nothing, so its failing does. It runs every day from the first, and only speaks from the last.
resource "aws_cloudwatch_metric_alarm" "family_rehearsal" {
  for_each            = local.family_rehearsal_there
  alarm_name          = "family-rehearsal-reminder-failed"
  alarm_description   = "The daily reminder that Family's rehearsal is to be gone on ${each.value.until} failed. Its log says why: /aws/lambda/family-rehearsal-reminder (family-rehearsal.tf)."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.family_rehearsal[each.key].function_name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
}

# ------------------------------------------------------------------------------------------ what it costs
# Everything in the module carries the one tag, and the main account sees the whole organization's bill. A month begins at nothing
# again, so a rehearsal over two months could cost twice this before the second message.
resource "aws_budgets_budget" "family_rehearsal" {
  for_each     = local.family_rehearsal_there
  name         = "family-rehearsal"
  budget_type  = "COST"
  limit_amount = "10"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  cost_filter {
    name   = "TagKeyValue"
    values = [format("user:Purpose$%s", "family-stage-rehearsal")]
  }
  dynamic "notification" {
    for_each = [5, 10]
    content {
      comparison_operator       = "GREATER_THAN"
      threshold                 = notification.value
      threshold_type            = "ABSOLUTE_VALUE"
      notification_type         = "ACTUAL"
      subscriber_sns_topic_arns = [aws_sns_topic.family_rehearsal[each.key].arn]
    }
  }
  depends_on = [aws_ce_cost_allocation_tag.purpose, aws_sns_topic_policy.family_rehearsal]
}

# AWS's own text names a budget and an account. This one goes to the reminder's function instead, which tells the owner what is running and what to do.
resource "aws_sns_topic" "family_rehearsal" {
  for_each = local.family_rehearsal_there
  name     = "family-rehearsal-cost"
}

resource "aws_sns_topic_policy" "family_rehearsal" {
  for_each = local.family_rehearsal_there
  arn      = aws_sns_topic.family_rehearsal[each.key].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "budgets.amazonaws.com" }
      Action    = "SNS:Publish"
      Resource  = aws_sns_topic.family_rehearsal[each.key].arn
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

resource "aws_lambda_permission" "family_rehearsal_cost" {
  for_each      = local.family_rehearsal_there
  statement_id  = "AllowSNS"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.family_rehearsal[each.key].function_name
  principal     = "sns.amazonaws.com"
  source_arn    = aws_sns_topic.family_rehearsal[each.key].arn
}

resource "aws_sns_topic_subscription" "family_rehearsal" {
  for_each  = local.family_rehearsal_there
  topic_arn = aws_sns_topic.family_rehearsal[each.key].arn
  protocol  = "lambda"
  endpoint  = aws_lambda_function.family_rehearsal[each.key].arn
}
