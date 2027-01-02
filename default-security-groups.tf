# default-security-groups.tf
#
# Every VPC's DEFAULT security group, emptied: no ingress and no egress (Security Hub EC2.2). Nothing here uses one.
# Every instance, launch template and launcher names its own group, and on 2026-10-19 none of these groups was attached
# to a network interface. A default group allows all traffic between its members and all egress, so anything launched
# without a group (a console click, a launch template that omits it) would get that silently; empty, it gets nothing
# and the mistake shows at once.
#
# aws_default_security_group adopts the group AWS made with the VPC (it cannot be created or deleted) and on apply
# REMOVES every rule it does not declare, so declaring none is the whole change. Removing the resource from Terraform
# leaves the group empty.
#
# One per VPC in each region where Security Hub runs its controls (us-west-1, us-west-2, us-east-1). A new VPC there gets
# its line here. The Ohio VPCs are not covered: Security Hub posture is off in us-east-2.
# scripts/test-security-hub-automation.py checks that no group here declares a rule.

# The AWS default VPCs this repository does not manage. us-west-2's is data.aws_vpc.west2_default (io-box.tf).
data "aws_vpc" "west1_default" {
  default = true
}

data "aws_vpc" "east1_default" {
  provider = aws.dr
  default  = true
}

# ============================================================ us-west-1
resource "aws_default_security_group" "main" {
  vpc_id = local.vpc_id # main.tf, the primary VPC
}

resource "aws_default_security_group" "west1_default" {
  vpc_id = data.aws_vpc.west1_default.id
}

resource "aws_default_security_group" "runner" {
  count  = var.enable_github_runner ? 1 : 0
  vpc_id = aws_vpc.runner[0].id # runner-vpc.tf
}

resource "aws_default_security_group" "pbox_fallback_us_west_1" {
  vpc_id = module.pbox_fallback_us_west_1.vpc_id # pbox-fallback.tf
}

# ============================================================ us-west-2
resource "aws_default_security_group" "west2_default" {
  provider = aws.west2
  vpc_id   = data.aws_vpc.west2_default.id
}

resource "aws_default_security_group" "pbox_fallback_us_west_2" {
  provider = aws.west2
  vpc_id   = module.pbox_fallback_us_west_2.vpc_id
}

# ============================================================ us-east-1
resource "aws_default_security_group" "east1_default" {
  provider = aws.dr
  vpc_id   = data.aws_vpc.east1_default.id
}

resource "aws_default_security_group" "pbox_fallback_us_east_1" {
  provider = aws.dr
  vpc_id   = module.pbox_fallback_us_east_1.vpc_id
}

# ============================================================ the staging and Dolphin accounts
# Their default VPCs' default groups, emptied the same way (EC2.2 alerted in both). On 2026-10-20 none was attached to a
# network interface; the Dolphin Redis service names its own group (dolphin-aws redis.tf), and staging runs nothing.
data "aws_vpc" "staging_west1_default" {
  provider = aws.staging
  default  = true
}

data "aws_vpc" "staging_east1_default" {
  provider = aws.staging_dr
  default  = true
}

data "aws_vpc" "dolphin_west1_default" {
  provider = aws.dolphin
  default  = true
}

resource "aws_default_security_group" "staging_west1_default" {
  provider = aws.staging
  vpc_id   = data.aws_vpc.staging_west1_default.id
}

resource "aws_default_security_group" "staging_east1_default" {
  provider = aws.staging_dr
  vpc_id   = data.aws_vpc.staging_east1_default.id
}

resource "aws_default_security_group" "dolphin_west1_default" {
  provider = aws.dolphin
  vpc_id   = data.aws_vpc.dolphin_west1_default.id
}

# dolphin-aws's CI build VPC (`dolphin-build-vpc`, 2026-12): its default group alerted EC2.2 on 2026-12-14 with AWS's stock
# self-referencing rule and no network interface attached. dolphin-aws owns the VPC; the default group is emptied here as
# every other one is, so dolphin-aws must not declare an aws_default_security_group for it too (the two would fight).
# A plural lookup, so a renamed, deleted or re-created VPC leaves no group to adopt instead of failing every plan.
data "aws_vpcs" "dolphin_build" {
  provider = aws.dolphin
  tags     = { Name = "dolphin-build-vpc" }
}

resource "aws_default_security_group" "dolphin_build" {
  for_each = toset(data.aws_vpcs.dolphin_build.ids)
  provider = aws.dolphin
  vpc_id   = each.value
}

# The weekly test restore's own network in Family's backup account (family-production-weekly-restore.tf), once that is on.
resource "aws_default_security_group" "family_weekly_restore" {
  count    = local.family_weekly_restore_enabled ? 1 : 0
  provider = aws.family_backup
  vpc_id   = module.family_weekly_restore[0].vpc_id
}

# The networks of Family's restores (family-restore-tasks.tf and family-production-restores.tf), once those are on.
resource "aws_default_security_group" "family_restore_stage" {
  for_each = module.family_restore_stage
  provider = aws.family
  vpc_id   = each.value.restores.vpc
}

resource "aws_default_security_group" "family_restore_prod" {
  for_each = module.family_restore_prod
  provider = aws.family_backup
  vpc_id   = each.value.restores.vpc
}

# The moves demo VPCs in the fcvm-fleet account (fcvm-moves.tf), once a stack's bundle is set.
resource "aws_default_security_group" "fcvm_moves" {
  for_each = local.fcvm_moves_up
  provider = aws.fcvm_fleet
  vpc_id   = aws_vpc.fcvm_moves[each.key].id
}
