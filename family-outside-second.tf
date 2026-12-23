# family-outside-second.tf -- the outside watcher a second time, in a region that is not Family's, with the whole way to
# the owner in that region (dolphin-labs #8192: a watcher outside Family's region and account).
#
# WHY: family-outside.tf runs in us-west-1, which is Family's region. A us-west-1 outage would take Family, that watcher
# and its way to the owner away together. This copy reads nothing in us-west-1: its functions, alarms, topics, Telegram
# and email functions (modules/family-alerts) and its own Telegram secret are all in the second region.
#
# THE SECRET: a second one, not a copy of alerts/telegram, so that its access rule is its own and the first is not
# touched. Its value is the same bot token and chat id, put there out of band once, from a 0600 file:
#   aws secretsmanager put-secret-value --region <second region> --secret-id alerts/telegram-outside --secret-string file://<file>
#
# WHO WATCHES IT: its alarms count a missing minute as a failed one, so a function that stops is told of from here. If
# the whole second region is away, nobody is told of that; the us-west-1 watcher still tells of Family.
#
# MESSAGES: from each watcher, one when Family stops answering and one when it answers again (CloudWatch acts on a
# change of state), so with both on, an outage is two of each. A release takes staging away for about 2 minutes, under
# the 5 an alarm needs.
#
# OFF until family_outside_second_region is set. Turning it on subscribes the owner's address (one confirmation email,
# to be announced first).
#
# COST: about $4 a month, as the first one, and $0.40 for its secret.

variable "family_outside_second_region" {
  type        = string
  default     = null
  description = "The second region the outside watcher runs in, e.g. us-east-2. Null: it is not created."
  validation {
    condition     = var.family_outside_second_region == null ? true : can(regex("^[a-z]{2}-[a-z]+-[0-9]$", var.family_outside_second_region)) && !contains(["us-west-1", "us-west-2"], var.family_outside_second_region)
    error_message = "The second watcher is a region outside Family's region and its backup region."
  }
}

variable "family_outside_second_cidr" {
  type        = string
  default     = "10.93.0.0/24"
  description = "The address range of the second watcher's own network (it peers with nothing)."
}

locals {
  family_outside_second = var.family_outside_second_region == null ? 0 : 1
}

provider "aws" {
  alias  = "outside_second"
  region = coalesce(var.family_outside_second_region, var.aws_region)
}

data "aws_availability_zones" "outside_second" {
  count    = local.family_outside_second
  provider = aws.outside_second
  state    = "available"
  # Lambda does not run in this one's networks.
  exclude_zone_ids = ["use1-az3"]
}

# ------------------------------------------------------------ a network with IPv6 only on its way out
resource "aws_vpc" "outside_second" {
  count                            = local.family_outside_second
  provider                         = aws.outside_second
  cidr_block                       = var.family_outside_second_cidr
  assign_generated_ipv6_cidr_block = true
  tags                             = { Name = "family-outside" }
}

# Every VPC's traffic goes to the audit bucket (security-monitoring.tf); this one's too.
resource "aws_flow_log" "outside_second" {
  count                    = local.family_outside_second
  provider                 = aws.outside_second
  vpc_id                   = aws_vpc.outside_second[0].id
  traffic_type             = "ALL"
  log_destination_type     = "s3"
  log_destination          = "${aws_s3_bucket.security_audit.arn}/vpc-flow"
  max_aggregation_interval = 600
  tags                     = { Name = "family-outside-flow-log", Managed = "terraform" }
  depends_on               = [aws_s3_bucket_policy.security_audit]
}

resource "aws_default_security_group" "outside_second" {
  count    = local.family_outside_second
  provider = aws.outside_second
  vpc_id   = aws_vpc.outside_second[0].id
  tags     = { Name = "family-outside-default-closed" }
}

resource "aws_egress_only_internet_gateway" "outside_second" {
  count    = local.family_outside_second
  provider = aws.outside_second
  vpc_id   = aws_vpc.outside_second[0].id
  tags     = { Name = "family-outside" }
}

resource "aws_subnet" "outside_second" {
  count                           = 2 * local.family_outside_second
  provider                        = aws.outside_second
  vpc_id                          = aws_vpc.outside_second[0].id
  availability_zone               = data.aws_availability_zones.outside_second[0].names[count.index]
  cidr_block                      = cidrsubnet(var.family_outside_second_cidr, 2, count.index)
  ipv6_cidr_block                 = cidrsubnet(aws_vpc.outside_second[0].ipv6_cidr_block, 8, count.index)
  assign_ipv6_address_on_creation = false
  map_public_ip_on_launch         = false
  tags                            = { Name = "family-outside-${count.index}" }
}

resource "aws_route_table" "outside_second" {
  count    = local.family_outside_second
  provider = aws.outside_second
  vpc_id   = aws_vpc.outside_second[0].id
  route {
    ipv6_cidr_block        = "::/0"
    egress_only_gateway_id = aws_egress_only_internet_gateway.outside_second[0].id
  }
  tags = { Name = "family-outside" }
}

resource "aws_route_table_association" "outside_second" {
  count          = 2 * local.family_outside_second
  provider       = aws.outside_second
  subnet_id      = aws_subnet.outside_second[count.index].id
  route_table_id = aws_route_table.outside_second[0].id
}

resource "aws_security_group" "outside_second" {
  count       = local.family_outside_second
  provider    = aws.outside_second
  name        = "family-outside"
  description = "family-outside: HTTPS out over IPv6, nothing in"
  vpc_id      = aws_vpc.outside_second[0].id
  ingress     = []
  egress {
    from_port        = 443
    to_port          = 443
    protocol         = "tcp"
    ipv6_cidr_blocks = ["::/0"]
  }
  tags = { Name = "family-outside" }
}

# ------------------------------------------------------------ the two functions
resource "aws_iam_role" "outside_second" {
  count = local.family_outside_second
  name  = "family-outside-second"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_cloudwatch_log_group" "outside_second" {
  for_each          = local.family_outside_second == 1 ? local.family_outside_networks : toset([])
  provider          = aws.outside_second
  name              = "/aws/lambda/family-outside-${lower(each.key)}"
  retention_in_days = 30
}

resource "aws_iam_role_policy" "outside_second" {
  count = local.family_outside_second
  name  = "family-outside-second"
  role  = aws_iam_role.outside_second[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteItsOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [for group in aws_cloudwatch_log_group.outside_second : "${group.arn}:*"]
      },
      {
        Sid    = "LambdaJoinsItToItsNetwork"
        Effect = "Allow"
        Action = [
          "ec2:CreateNetworkInterface", "ec2:DeleteNetworkInterface", "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeSubnets", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
        ]
        Resource = "*"
      },
      {
        Sid      = "NotTheCodeItself"
        Effect   = "Deny"
        Action   = "ec2:*"
        Resource = "*"
        Condition = { ArnLike = {
          "lambda:SourceFunctionArn" = "arn:aws:lambda:${var.family_outside_second_region}:${data.aws_caller_identity.current.account_id}:function:family-outside-*"
        } }
      },
    ]
  })
}

resource "aws_lambda_function" "outside_second" {
  for_each         = aws_cloudwatch_log_group.outside_second
  provider         = aws.outside_second
  function_name    = "family-outside-${lower(each.key)}"
  role             = aws_iam_role.outside_second[0].arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 50
  memory_size      = 128
  filename         = data.archive_file.family_outside.output_path
  source_code_hash = data.archive_file.family_outside.output_base64sha256

  environment {
    variables = {
      NETWORK = each.key
      # Whether it answers, and nothing else: the database's rules are the us-west-1 watcher's to alarm on.
      TARGETS = jsonencode([for target in jsondecode(local.family_outside_asks) : merge(target, { rules = false })])
    }
  }

  dynamic "vpc_config" {
    for_each = each.key == "IPv6" ? [1] : []
    content {
      subnet_ids                  = aws_subnet.outside_second[*].id
      security_group_ids          = [aws_security_group.outside_second[0].id]
      ipv6_allowed_for_dual_stack = true
    }
  }

  depends_on = [aws_iam_role_policy.outside_second]
}

resource "aws_cloudwatch_event_rule" "outside_second" {
  count               = local.family_outside_second
  provider            = aws.outside_second
  name                = "family-outside"
  description         = "Ask Family's public address whether it answers"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "outside_second" {
  for_each = aws_lambda_function.outside_second
  provider = aws.outside_second
  rule     = aws_cloudwatch_event_rule.outside_second[0].name
  arn      = each.value.arn
}

resource "aws_lambda_permission" "outside_second" {
  for_each      = aws_lambda_function.outside_second
  provider      = aws.outside_second
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = each.value.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.outside_second[0].arn
}

resource "aws_lambda_function_event_invoke_config" "outside_second" {
  for_each               = aws_lambda_function.outside_second
  provider               = aws.outside_second
  function_name          = each.value.function_name
  maximum_retry_attempts = 0
}

# ------------------------------------------------------------ the way to the owner, in this region
resource "aws_secretsmanager_secret" "outside_second" {
  count                   = local.family_outside_second
  provider                = aws.outside_second
  name                    = "alerts/telegram-outside"
  description             = "Telegram bot token and chat id for the second outside watcher (JSON bot_token, chat_id); value supplied out of band."
  recovery_window_in_days = 7
  tags                    = { Name = "alerts/telegram-outside" }
}

resource "aws_secretsmanager_secret_policy" "outside_second" {
  count      = local.family_outside_second
  provider   = aws.outside_second
  secret_arn = aws_secretsmanager_secret.outside_second[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "OnlyAdministrationAndTheWatchersTelegramFunctionCanRead"
      Effect    = "Deny"
      Principal = "*"
      Action    = "secretsmanager:GetSecretValue"
      Resource  = "*"
      Condition = { ArnNotLike = { "aws:PrincipalArn" = concat(local.games_mp_admin_principals, ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/family-alerts-telegram"]) } }
    }]
  })
}

module "family_outside_alerts" {
  count  = local.family_outside_second
  source = "./modules/family-alerts"
  providers = {
    aws = aws.outside_second
  }
  account_id          = data.aws_caller_identity.current.account_id
  account_name        = "outside watcher"
  region              = var.family_outside_second_region
  email_endpoint      = data.aws_ssm_parameter.alert_email.value
  telegram_secret_arn = aws_secretsmanager_secret.outside_second[0].arn
}

# ------------------------------------------------------------ the alarms
resource "aws_cloudwatch_metric_alarm" "outside_second" {
  for_each            = local.family_outside_second == 1 ? local.family_outside_checks : {}
  provider            = aws.outside_second
  alarm_name          = "family-${local.family_outside_site}-${each.key}-silent"
  alarm_description   = "Family's ${each.value.service} on ${local.family_outside_site} has not answered over ${each.value.network} for 5 minutes, seen from ${var.family_outside_second_region}. Sends nothing itself."
  namespace           = "FamilyOutside"
  metric_name         = "Answered"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  dimensions = {
    Site    = local.family_outside_site
    Service = each.value.service
    Network = each.value.network
  }
}

resource "aws_cloudwatch_composite_alarm" "outside_second" {
  count             = local.family_outside_second
  provider          = aws.outside_second
  alarm_name        = "family-${local.family_outside_site}-not-answering"
  alarm_description = "Family's ${local.family_outside_site} has not answered for 5 minutes, or the watcher has stopped looking, seen from ${var.family_outside_second_region}."
  alarm_rule        = join(" OR ", [for key in sort(keys(aws_cloudwatch_metric_alarm.outside_second)) : "ALARM(\"${aws_cloudwatch_metric_alarm.outside_second[key].alarm_name}\")"])
  alarm_actions     = [module.family_outside_alerts[0].ingress_topic_arn]
  ok_actions        = [module.family_outside_alerts[0].ingress_topic_arn]
}
