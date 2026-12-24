# The restores' own network. The session a task is handed works only from here (the hand-out's session policy
# holds it to this VPC), so the copies, the keys and the log are reached through endpoints in it. The service being
# restored is on the internet, which the tasks reach with a public address: nothing here is charged by the hour
# unless `endpoints_on`.

variable "availability_zone" {
  type        = string
  description = "The one zone the restores run in."
}

variable "cidr" {
  type    = string
  default = "10.90.0.0/24"
}

variable "endpoints_on" {
  type        = bool
  default     = false
  description = "The private endpoints for KMS, the log, STS and the hand-out function, charged by the hour. On before a run."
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
  description = "A restore's task: HTTPS out, nothing in"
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
  for_each            = var.endpoints_on ? toset(["kms", "logs", "sts", "lambda"]) : toset([])
  vpc_id              = aws_vpc.restores.id
  service_name        = "com.amazonaws.${var.region}.${each.value}"
  vpc_endpoint_type   = "Interface"
  subnet_ids          = [aws_subnet.restores.id]
  security_group_ids  = [aws_security_group.restores.id]
  private_dns_enabled = true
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
