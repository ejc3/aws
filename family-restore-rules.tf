# Who may register, start and attach to a restore of a Family environment, and the record of it (modules/family-restore-rules; README, "Family's
# restores: who may start one"). A PROPOSAL, OFF: no environment is named, and neither the tasks nor the roles are made yet (dolphin-labs-hq/dolphin-labs#9448).
#
# ORDER for a change of anything the rule protects (the task roles, the owner's role, the cluster, the alarm): three applies. First
# rules_on = false and nothing else, then the change, then true again. A new image and a new task definition need none of that.
locals {
  # The names come from modules/family-restore-tasks (rule_inputs), and alarm.publishers from here.
  # stage = { account_id, region, apply_role, person_role, starter, cluster, tasks, execution_role, buckets, alarm, rules_on }
  family_restores = {}
  # "arn:aws:s3:::<bucket of the copies>/" and "arn:aws:s3:::<bucket of the records>/restore-reports/"
  family_restore_records = []
}

module "family_restore_rules" {
  for_each       = local.family_restores
  source         = "./modules/family-restore-rules"
  name           = "family-${each.key}"
  account_id     = each.value.account_id
  region         = each.value.region
  apply_role     = each.value.apply_role
  person_role    = each.value.person_role
  starter        = each.value.starter
  cluster        = each.value.cluster
  tasks          = each.value.tasks
  execution_role = each.value.execution_role
  buckets        = each.value.buckets
  alarm          = each.value.alarm
  rules_on       = each.value.rules_on
}
