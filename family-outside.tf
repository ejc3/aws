# family-outside.tf -- tells the owner when Family stops answering, seen from outside.
#
# WHY (dolphin-labs #8006, a condition before the first real household): nothing told anybody when Family's staging was
# away. Staging gets it first. Production's own copy will send to its own family-alerts topic.
#
# WHAT: scripts/family-outside.py every minute, as two functions: one on Lambda's own network (IPv4), and one in two small
# subnets whose only way out is IPv6, so that it cannot fall back to IPv4. Each asks, on Family's public address:
#   api   /healthz, which says family: on
#   sync  the sync service's connection path without a connection. zero-cache itself answers that with a 404 in its own
#         JSON; with zero-cache away, the tunnel answers 502, and for any other path a 404 without JSON.
# Neither signs in: that a change really arrives on a second device is the release's own signed-in check.
#
# THE ALARM: one for each service and network, on 5 failed minutes in a row; no result counts as failed, so a function
# that stops is noticed too. A release takes staging away for about 2 minutes and stays under that. Those four send
# nothing. One alarm over them does, so that an outage is one message, by the path of the other sites' alarms
# (cost-alerts: the email, and Telegram through alert-telegram.tf).
#
# THE DATABASE'S ACCESS RULES: /healthz also says whether they are as they were set (databaseRules; dolphin-labs #7803). Two
# alarms of their own, so that the message says which it is: at once when they differ, and after 5 readings in a row in which
# the API can't tell. While Family is away they stay as they are, and the alarm above speaks. Only "ok" clears the first.
# An API that doesn't say the word counts as one that can't tell: it must be live there (dolphin-labs #8359) before the apply.
#
# THE DELETION SWEEP AND THE CERTIFICATE: /healthz says whether what is due for deletion is being deleted (sweep): an alarm
# after 5 readings in a row that are not ok. "starting" counts for neither. The checks also count the days the public
# certificate has left, and speak under 14 and again under 7: it renews itself well before that. A replication slot nobody
# reads (replicationSlots) fills the database's disk: an alarm after 15 readings in a row that are not ok. The API's word on
# visitor addresses (visitorAddress): an alarm after 10 readings in a row that are neither on nor off.
#
# COST: about $5 a month (10 metrics, 11 alarms and the one over four of them). No NAT, no public IPv4 address, no endpoint.

locals {
  family_outside_site = "staging"
  family_outside_host = "family-sync-stage.dolphin-labs.dev"
  family_outside_targets = {
    api = { path = "/healthz", status = 200, says = { family = "on" }, rules = true }
    # Any version number does: no plain request is a sync connection.
    sync = { path = "/sync/v1/connect", status = 404, says = { error = "Not Found", statusCode = 404 } }
  }
  # What each function is told to ask, the same in both regions (family-outside-second.tf).
  family_outside_asks = jsonencode([for service, target in local.family_outside_targets : merge(target, {
    site = local.family_outside_site, service = service, host = local.family_outside_host
  })])
  family_outside_networks = toset(["IPv4", "IPv6"])
  family_outside_checks = {
    for pair in setproduct(keys(local.family_outside_targets), local.family_outside_networks) :
    "${pair[0]}-${lower(pair[1])}" => { service = pair[0], network = pair[1] }
  }
}

data "archive_file" "family_outside" {
  type        = "zip"
  output_path = "${path.module}/.terraform/family-outside.zip"
  source {
    filename = "index.py"
    content  = file("${path.module}/scripts/family-outside.py")
  }
}

# ------------------------------------------------------------ the subnets with IPv6 only on their way out
# In the primary VPC (main.tf), not one of their own: us-west-1 has 4 of its 5 VPCs, and this one already has its flow log
# (security-monitoring.tf) and an emptied default group (default-security-groups.tf). As games-multiplayer.tf does, the
# /24's number is the /64's too, and the subnets have their own route table: no internet gateway, no peer.
locals {
  family_outside_subnets = {
    a = { az = aws_subnet.subnet_a.availability_zone, index = 72 }
    b = { az = aws_subnet.subnet_b.availability_zone, index = 73 }
  }
}

resource "aws_egress_only_internet_gateway" "family_outside" {
  vpc_id = local.vpc_id
  tags   = { Name = "family-outside" }
}

resource "aws_subnet" "family_outside" {
  for_each                        = local.family_outside_subnets
  vpc_id                          = local.vpc_id
  availability_zone               = each.value.az
  cidr_block                      = cidrsubnet(data.aws_vpc.selected.cidr_block, 8, each.value.index)
  ipv6_cidr_block                 = cidrsubnet(aws_vpc_ipv6_cidr_block_association.main.ipv6_cidr_block, 8, each.value.index)
  assign_ipv6_address_on_creation = false # EC2.15 counts it as public; Lambda needs only the two address ranges
  map_public_ip_on_launch         = false
  tags                            = { Name = "family-outside-${each.key}" }
}

# No 0.0.0.0/0: an IPv4 connection from here to the internet goes nowhere.
resource "aws_route_table" "family_outside" {
  vpc_id = local.vpc_id
  route {
    ipv6_cidr_block        = "::/0"
    egress_only_gateway_id = aws_egress_only_internet_gateway.family_outside.id
  }
  tags = { Name = "family-outside" }
}

resource "aws_route_table_association" "family_outside" {
  for_each       = aws_subnet.family_outside
  subnet_id      = each.value.id
  route_table_id = aws_route_table.family_outside.id
}

resource "aws_security_group" "family_outside" {
  name        = "family-outside"
  description = "family-outside: HTTPS out over IPv6, nothing in"
  vpc_id      = local.vpc_id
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
resource "aws_iam_role" "family_outside" {
  name = "family-outside"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "family_outside" {
  name = "family-outside"
  role = aws_iam_role.family_outside.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "WriteItsOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = [for group in aws_cloudwatch_log_group.family_outside : "${group.arn}:*"]
      },
      {
        # Lambda itself joins the function to its network with these. They cannot be limited to one network.
        Sid    = "LambdaJoinsItToItsNetwork"
        Effect = "Allow"
        Action = [
          "ec2:CreateNetworkInterface", "ec2:DeleteNetworkInterface", "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeSubnets", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
        ]
        Resource = "*"
      },
      {
        # And the function's own code may not use them.
        Sid      = "NotTheCodeItself"
        Effect   = "Deny"
        Action   = "ec2:*"
        Resource = "*"
        Condition = { ArnLike = {
          "lambda:SourceFunctionArn" = "arn:aws:lambda:${var.aws_region}:${data.aws_caller_identity.current.account_id}:function:family-outside-*"
        } }
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "family_outside" {
  for_each          = local.family_outside_networks
  name              = "/aws/lambda/family-outside-${lower(each.key)}"
  retention_in_days = 30
}

resource "aws_lambda_function" "family_outside" {
  for_each         = local.family_outside_networks
  function_name    = "family-outside-${lower(each.key)}"
  role             = aws_iam_role.family_outside.arn
  handler          = "index.handler"
  runtime          = "python3.12"
  architectures    = ["arm64"]
  timeout          = 50 # under its minute: the next run starts on time
  memory_size      = 128
  filename         = data.archive_file.family_outside.output_path
  source_code_hash = data.archive_file.family_outside.output_base64sha256

  environment {
    variables = {
      NETWORK = each.key
      TARGETS = local.family_outside_asks_here
    }
  }

  dynamic "vpc_config" {
    for_each = each.key == "IPv6" ? [1] : []
    content {
      subnet_ids                  = [for subnet in aws_subnet.family_outside : subnet.id]
      security_group_ids          = [aws_security_group.family_outside.id]
      ipv6_allowed_for_dual_stack = true
    }
  }

  tags = { Name = "family-outside-${lower(each.key)}" }

  depends_on = [aws_cloudwatch_log_group.family_outside, aws_iam_role_policy.family_outside]
}

resource "aws_cloudwatch_event_rule" "family_outside" {
  name                = "family-outside"
  description         = "Ask Family's public address whether it answers"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "family_outside" {
  for_each = aws_lambda_function.family_outside
  rule     = aws_cloudwatch_event_rule.family_outside.name
  arn      = each.value.arn
}

resource "aws_lambda_permission" "family_outside" {
  for_each      = aws_lambda_function.family_outside
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = each.value.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.family_outside.arn
}

# A run that failed is not run again: the next minute's is, and a late answer would count for the wrong minute.
resource "aws_lambda_function_event_invoke_config" "family_outside" {
  for_each               = aws_lambda_function.family_outside
  function_name          = each.value.function_name
  maximum_retry_attempts = 0
}

# ------------------------------------------------------------ the alarms
resource "aws_cloudwatch_metric_alarm" "family_outside" {
  for_each            = local.family_outside_checks
  alarm_name          = "family-${local.family_outside_site}-${each.key}-silent"
  alarm_description   = "Family's ${each.value.service} on ${local.family_outside_site} has not answered over ${each.value.network} for 5 minutes. The log of the function family-outside-${lower(each.value.network)} says what was wrong. Sends nothing itself (family-outside.tf)."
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

resource "aws_cloudwatch_composite_alarm" "family_outside" {
  alarm_name        = "family-${local.family_outside_site}-not-answering"
  alarm_description = "Family's ${local.family_outside_site} has not answered from outside for 5 minutes. Which part (api or sync, IPv4 or IPv6) is in the alarm's reason. First look at the ECS service's events in the Family account: a release may have failed and gone back. Then read the task's log (dolphin-labs docs/family/PRODUCTION.md, section 7)."
  alarm_rule        = join(" OR ", [for key in sort(keys(aws_cloudwatch_metric_alarm.family_outside)) : "ALARM(\"${aws_cloudwatch_metric_alarm.family_outside[key].alarm_name}\")"])
  alarm_actions     = [aws_sns_topic.cost_alerts.arn]
  ok_actions        = [aws_sns_topic.cost_alerts.arn]
}

locals {
  family_outside_rules_alarms = {
    differ  = { metric = "RulesDiffer", minutes = 1, says = "are not as they were set. Treat it as urgent" }
    unclear = { metric = "RulesUnclear", minutes = 5, says = "could not be checked, 5 readings in a row, or the API doesn't say" }
  }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_rules" {
  for_each            = local.family_outside_rules_alarms
  alarm_name          = "family-${local.family_outside_site}-database-rules-${each.key}"
  alarm_description   = "The database's access rules on Family's ${local.family_outside_site} ${each.value.says}. What to do: dolphin-labs docs/family/PRODUCTION.md, \"A database rule changed\"."
  namespace           = "FamilyOutside"
  metric_name         = each.value.metric
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = each.value.minutes
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "ignore" # Family is away: those minutes count for neither
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_site }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_sweep" {
  alarm_name          = "family-${local.family_outside_site}-sweep-late"
  alarm_description   = "Family's ${local.family_outside_site} has not swept what is due for deletion, 5 readings in a row, or the API doesn't say. The API's log says only 'family: the deletion sweep failed' for a failed run, without the cause, and nothing for one that stopped."
  namespace           = "FamilyOutside"
  metric_name         = "SweepLate"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "ignore" # away or just started: those minutes count for neither
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_site }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_certificate" {
  for_each            = toset(["14", "7"])
  alarm_name          = "family-${local.family_outside_site}-certificate-under-${each.key}-days"
  alarm_description   = "The public certificate of Family's ${local.family_outside_site} has under ${each.key} days left and has not renewed. Look at the certificate of ${local.family_outside_host} in Cloudflare."
  namespace           = "FamilyOutside"
  metric_name         = "CertificateDays"
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = tonumber(each.key)
  treat_missing_data  = "ignore" # no connection, no certificate to read: the alarm on silence speaks
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_site }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_slot" {
  alarm_name          = "family-${local.family_outside_site}-slot-unread"
  alarm_description   = "A replication slot of Family's ${local.family_outside_site} database has not been read for 15 minutes, or the API cannot tell. Is zero-cache running? An unread slot fills the disk."
  namespace           = "FamilyOutside"
  metric_name         = "SlotUnread"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 15
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "ignore" # away, or an API that does not say it: neither late nor all clear
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_site }
}

resource "aws_cloudwatch_metric_alarm" "family_outside_visitor" {
  alarm_name          = "family-${local.family_outside_site}-visitor-address"
  alarm_description   = "Family's ${local.family_outside_site} API has not said visitorAddress on or off for 10 minutes (misconfigured, refused, or still checking). For misconfigured, search the API's log for 'visitor keys'; for refused, compare the website Worker's FAMILY_VISITOR_KEY with the API's keys and check the clocks. A recovery after a release does not prove a fix of refused: the API forgets it at a restart, until the next signed call. An API that does not say the word counts for neither."
  namespace           = "FamilyOutside"
  metric_name         = "VisitorAddressBad"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 10
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "ignore" # away, or an API that does not say it
  alarm_actions       = [aws_sns_topic.cost_alerts.arn]
  ok_actions          = [aws_sns_topic.cost_alerts.arn]
  dimensions          = { Site = local.family_outside_site }
}
