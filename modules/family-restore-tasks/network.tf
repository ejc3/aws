# The restores' own network. The session a task is handed works only from here (the hand-out's session policy
# holds it to this VPC), so the copies, the keys and the log are reached through endpoints in it. The service being
# restored is on the internet, which the tasks reach with a public address: nothing here is charged by the hour
# but the endpoints, and those are deleted by AWS itself at `endpoints_until`.

variable "availability_zone" {
  type        = string
  description = "The one zone the restores run in."
}

variable "cidr" {
  type    = string
  default = "10.90.0.0/24"
}

variable "whole" {
  type        = bool
  default     = false
  description = "Whether a whole restore may reach the key service's two lock tables from here (modules/family-recovery-key, serves). Then there is a way to each, and one private endpoint more by the hour."
}

variable "endpoints_until" {
  type        = string
  default     = null
  description = "Before a run: until when the private endpoints for KMS, the log, STS and the hand-out function stand, in UTC (2027-01-08T20:00:00Z). They are charged by the hour. At that time AWS deletes them, whatever became of the run; a time that has passed counts as none."
  validation {
    condition     = var.endpoints_until == null ? true : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", var.endpoints_until)) && try(timecmp(var.endpoints_until, timeadd(plantimestamp(), "24h")) <= 0, false)
    error_message = "A time in UTC, at most 24 hours from now."
  }
}

locals {
  # A quarter of an hour at least: a schedule for a time that passes while this is applied would never run.
  endpoints_on = var.endpoints_until == null ? false : timecmp(var.endpoints_until, timeadd(plantimestamp(), "15m")) > 0
  # The rehearsal's budget counts by this tag (family-rehearsal.tf).
  endpoint_tags = var.rehearsal == null ? {} : { Purpose = "${var.name}-rehearsal" }
  # The second lock table is in another Region, which the endpoint reaches from here. For the rehearsal, and for a whole restore once it may write locks (var.whole).
  to_tables     = var.rehearsal != null || var.whole
  second_region = "us-west-2"
}

resource "aws_vpc" "restores" {
  cidr_block           = var.cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "${var.name}-restores" }
}

resource "aws_subnet" "restores" {
  vpc_id            = aws_vpc.restores.id
  cidr_block        = var.cidr
  availability_zone = var.availability_zone
  tags              = { Name = "${var.name}-restores" }
}

resource "aws_internet_gateway" "restores" {
  vpc_id = aws_vpc.restores.id
}

resource "aws_route_table" "restores" {
  vpc_id = aws_vpc.restores.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.restores.id
  }
}

resource "aws_route_table_association" "restores" {
  subnet_id      = aws_subnet.restores.id
  route_table_id = aws_route_table.restores.id
}

# nothing comes in; out on 443 only
resource "aws_security_group" "restores" {
  name        = "${var.name}-restores"
  description = "A restore task: HTTPS out, nothing in"
  vpc_id      = aws_vpc.restores.id
}

resource "aws_vpc_security_group_egress_rule" "https" {
  security_group_id = aws_security_group.restores.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_ingress_rule" "endpoints" {
  security_group_id            = aws_security_group.restores.id
  referenced_security_group_id = aws_security_group.restores.id
  ip_protocol                  = "tcp"
  from_port                    = 443
  to_port                      = 443
  description                  = "The task to the endpoints, which carry this same group"
}

resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.restores.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.restores.id]
}

resource "aws_vpc_endpoint" "private" {
  for_each            = local.endpoints_on ? toset(["kms", "logs", "sts", "lambda"]) : toset([])
  vpc_id              = aws_vpc.restores.id
  service_name        = "com.amazonaws.${var.region}.${each.value}"
  vpc_endpoint_type   = "Interface"
  subnet_ids          = [aws_subnet.restores.id]
  security_group_ids  = [aws_security_group.restores.id]
  private_dns_enabled = true
  tags                = local.endpoint_tags
}

# The lock tables. The first by a gateway, which is free.
resource "aws_vpc_endpoint" "tables" {
  count             = local.to_tables ? 1 : 0
  vpc_id            = aws_vpc.restores.id
  service_name      = "com.amazonaws.${var.region}.dynamodb"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.restores.id]
}

# The second by an endpoint to the other Region. DynamoDB offers no private name for one, so this network has its own: the program asks for the
# ordinary address and is led inside. Without the endpoint that address leads nowhere from here, and the write is refused, never sent around.
resource "aws_vpc_endpoint" "second_table" {
  count               = local.to_tables && local.endpoints_on ? 1 : 0
  vpc_id              = aws_vpc.restores.id
  service_name        = "com.amazonaws.${local.second_region}.dynamodb"
  service_region      = local.second_region
  vpc_endpoint_type   = "Interface"
  subnet_ids          = [aws_subnet.restores.id]
  security_group_ids  = [aws_security_group.restores.id]
  private_dns_enabled = false
  tags                = local.endpoint_tags
}

resource "aws_route53_zone" "second_table" {
  count         = local.to_tables && local.endpoints_on ? 1 : 0
  name          = "dynamodb.${local.second_region}.amazonaws.com"
  comment       = "Only inside the restores' network: the second lock table by its private endpoint (ejc3/aws modules/family-restore-tasks)."
  force_destroy = true
  tags          = local.endpoint_tags
  vpc {
    vpc_id = aws_vpc.restores.id
  }
}

resource "aws_route53_record" "second_table" {
  count   = local.to_tables && local.endpoints_on ? 1 : 0
  zone_id = aws_route53_zone.second_table[0].zone_id
  name    = "dynamodb.${local.second_region}.amazonaws.com"
  type    = "A"
  alias {
    name                   = aws_vpc_endpoint.second_table[0].dns_entry[0].dns_name
    zone_id                = aws_vpc_endpoint.second_table[0].dns_entry[0].hosted_zone_id
    evaluate_target_health = false
  }
}

# ------------------------------------------------------------------------------------------ their end
# AWS's scheduler deletes the endpoints itself at that time: no program of ours has to be awake, and a run that hangs or breaks off changes nothing.
# It asks again for a day if it's refused. The next apply finds them gone, and the time passed.
locals {
  hourly = merge({ for name, endpoint in aws_vpc_endpoint.private : name => endpoint.id }, { for i, endpoint in aws_vpc_endpoint.second_table : "second-table" => endpoint.id })
  # All at once, and half an hour later each by itself: AWS says "done" also when it could not delete one of them, and may refuse a call that names one already gone.
  endpoints_ends = merge({ end = { after = "0m", ids = values(local.hourly) } }, { for name, id in local.hourly : "again-${name}" => { after = "30m", ids = [id] } })
}

resource "aws_iam_role" "endpoints_end" {
  count = local.endpoints_on ? 1 : 0
  name  = "${var.name}-restore-endpoints-end"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = var.account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "endpoints_end" {
  count = local.endpoints_on ? 1 : 0
  name  = "delete-these-endpoints"
  role  = aws_iam_role.endpoints_end[0].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "ec2:DeleteVpcEndpoints", Resource = [for id in values(local.hourly) : "arn:aws:ec2:${local.here}:vpc-endpoint/${id}"] }]
  })
}

resource "aws_scheduler_schedule" "endpoints_end" {
  for_each                     = { for name, end in local.endpoints_ends : name => end if local.endpoints_on }
  name                         = "${var.name}-restore-endpoints-${each.key}"
  description                  = "Deletes the restores' private endpoints, which are charged by the hour."
  schedule_expression          = "at(${trimsuffix(timeadd(var.endpoints_until, each.value.after), "Z")})"
  schedule_expression_timezone = "UTC"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = "arn:aws:scheduler:::aws-sdk:ec2:deleteVpcEndpoints"
    role_arn = aws_iam_role.endpoints_end[0].arn
    input    = jsonencode({ VpcEndpointIds = each.value.ids })
    retry_policy {
      maximum_event_age_in_seconds = 86400
      maximum_retry_attempts       = 185
    }
  }
  depends_on = [aws_iam_role_policy.endpoints_end]
}

# What modules/family-recovery-key takes as `restores`.
output "restores" {
  value = {
    cluster         = aws_ecs_cluster.restores.name
    vpc             = aws_vpc.restores.id
    subnets         = [aws_subnet.restores.id]
    security_groups = [aws_security_group.restores.id]
    topic           = aws_sns_topic.uses.name
    runner = {
      family     = local.tasks.keys
      role       = aws_iam_role.task["keys"].name
      containers = ["restore"]
    }
  }
}

# The rehearsal's own task, for modules/family-recovery-key's `rehearsal`.
output "rehearsal_runner" {
  value = var.rehearsal == null ? null : { family = local.tasks.rehearsal, role = aws_iam_role.task["rehearsal"].name, containers = [local.container_of.rehearsal] }
}
