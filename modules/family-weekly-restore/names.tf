# The task holds a whole copy of the database, and its network lets https out to anywhere, since closing it takes private ways into three of
# Amazon's services, about $24 a month. So it finds only the names it needs: a program that would send the copy elsewhere gets no address there.
# **What it doesn't stop:** one that already has a number instead of a name.
#
# Its own switch: a name that is missing here stops the restore, so it is turned on after one that worked, and that one is run once more.
variable "names_only" {
  type        = bool
  default     = false
  description = "Whether the task finds only the names in names.tf."
}

locals {
  registry = split("/", local.program.image)[0]
  names = [
    "${var.copies.primary_bucket}.s3.${var.region}.amazonaws.com.",
    "api.ecr.${var.region}.amazonaws.com.",
    "${local.registry}.",
    "prod-${var.region}-starport-layer-bucket.s3.${var.region}.amazonaws.com.", # where ECR keeps an image's layers
    "logs.${var.region}.amazonaws.com.",
    # The image that fetches the copy: Amazon's public registry, and where that keeps its layers (its answers lead there).
    "public.ecr.aws.",
    "d5l0dvt14r5h8.cloudfront.net.",
  ]
}

resource "aws_route53_resolver_firewall_domain_list" "names" {
  for_each = var.names_only ? { needed = local.names, all = ["*."] } : {}
  name     = "${local.name}-${each.key}"
  domains  = each.value
}

resource "aws_route53_resolver_firewall_rule_group" "names" {
  count = var.names_only ? 1 : 0
  name  = local.name
}

resource "aws_route53_resolver_firewall_rule" "needed" {
  count                              = var.names_only ? 1 : 0
  name                               = "needed"
  action                             = "ALLOW"
  priority                           = 100
  firewall_rule_group_id             = aws_route53_resolver_firewall_rule_group.names[0].id
  firewall_domain_list_id            = aws_route53_resolver_firewall_domain_list.names["needed"].id
  firewall_domain_redirection_action = "TRUST_REDIRECTION_DOMAIN" # where Amazon points one of these names on
}

resource "aws_route53_resolver_firewall_rule" "all" {
  count                   = var.names_only ? 1 : 0
  name                    = "nothing-else"
  action                  = "BLOCK"
  block_response          = "NXDOMAIN"
  priority                = 200
  firewall_rule_group_id  = aws_route53_resolver_firewall_rule_group.names[0].id
  firewall_domain_list_id = aws_route53_resolver_firewall_domain_list.names["all"].id
}

resource "aws_route53_resolver_firewall_rule_group_association" "names" {
  count                  = var.names_only ? 1 : 0
  name                   = local.name
  firewall_rule_group_id = aws_route53_resolver_firewall_rule_group.names[0].id
  priority               = 101
  vpc_id                 = aws_vpc.this.id
}

# If the check itself fails, nothing is found: the restore stops, and that is noticed.
resource "aws_route53_resolver_firewall_config" "names" {
  count              = var.names_only ? 1 : 0
  resource_id        = aws_vpc.this.id
  firewall_fail_open = "DISABLED"
}

# Each name that was asked for, and whether it was refused: where to look when a restore stops for want of one.
resource "aws_cloudwatch_log_group" "names" {
  count             = var.names_only ? 1 : 0
  name              = "/aws/route53resolver/${local.name}"
  retention_in_days = 30
}

resource "aws_route53_resolver_query_log_config" "names" {
  count           = var.names_only ? 1 : 0
  name            = local.name
  destination_arn = aws_cloudwatch_log_group.names[0].arn
}

resource "aws_route53_resolver_query_log_config_association" "names" {
  count                        = var.names_only ? 1 : 0
  resolver_query_log_config_id = aws_route53_resolver_query_log_config.names[0].id
  resource_id                  = aws_vpc.this.id
}
