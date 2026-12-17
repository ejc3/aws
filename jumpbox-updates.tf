# jumpbox-updates.tf
#
# Keeps both admin boxes (jumpbox, jumpbox-2) fully up to date and lets each restart itself when an update needs it,
# on alternate days, and only while the other is up (owner, 2026-12-12: "the box can be restarted when needed", "make
# sure it's day offset with this one", "make sure each other is up before restarting", "every other day each has
# permission to restart as long as the other is healthy").
#
# WHY. Ubuntu's unattended-upgrades on these boxes took the security pocket only and never rebooted, so bug-fix updates
# piled up (jumpbox-2 had 108 pending on 2026-12-12) and installed kernel and library updates waited for a reboot nobody
# did. jumpbox-2's gh token had also gone stale unnoticed.
#
# HOW. Two SSM State Manager associations (Run Command on a schedule: no service on the box, the admin -> box direction):
#   jumpbox-apt-updates   daily, both boxes: a config file adding noble-updates to unattended-upgrades' origins and
#                         keeping its own reboot off. The distro's daily apt timers then install everything.
#   jumpbox-reboot-<box>  daily at 10:00 UTC (early morning in the US), retrying every 15 minutes until 13:00, acting
#                         only on the box's own days:
#                         jumpbox on even days since 1970-01-01 (UTC), jumpbox-2 on odd ones, so the two never share a
#                         day. On its day it reboots only if
#                         /var/run/reboot-required exists, no Terraform run holds the run lock or is running, and the
#                         OTHER admin box is running with both EC2 status checks ok. A failed check is retried 15
#                         minutes later; after a reboot the file is gone.
# The other box's state is read with the box's own instance role (both jumpboxes hold administration), by instance id.
locals {
  # The parity of the UTC day number (days since 1970-01-01) on which each box may restart. Never the same: one admin box
  # is always up, and alternate days hold across month and year ends, which a cron day-of-month would not.
  jumpbox_reboot_parity = { jumpbox = 0, "jumpbox-2" = 1 }
  jumpbox_update_ids = merge(
    var.enable_jumpbox ? { jumpbox = aws_instance.jumpbox[0].id } : {},
    var.enable_jumpbox_2 ? { "jumpbox-2" = aws_instance.jumpbox_2[0].id } : {},
  )
  jumpbox_apt_updates_conf = <<-CONF
    // Written by the jumpbox-apt-updates SSM association (jumpbox-updates.tf). Do not edit.
    Unattended-Upgrade::Allowed-Origins { "$${distro_id}:$${distro_codename}-updates"; };
    Unattended-Upgrade::Automatic-Reboot "false";
  CONF
}

resource "aws_ssm_association" "jumpbox_apt_updates" {
  count = length(local.jumpbox_update_ids) > 0 ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "jumpbox-apt-updates"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "2"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = values(local.jumpbox_update_ids)
  }

  parameters = {
    commands         = "set -eu\ncat > /etc/apt/apt.conf.d/52jumpbox-updates.new <<'APT'\n${local.jumpbox_apt_updates_conf}APT\nmv -f /etc/apt/apt.conf.d/52jumpbox-updates.new /etc/apt/apt.conf.d/52jumpbox-updates\necho 'unattended-upgrades: noble-updates added, its own reboot off'"
    executionTimeout = "60"
  }
}

resource "aws_ssm_association" "jumpbox_reboot" {
  for_each = local.jumpbox_update_ids

  name             = "AWS-RunShellScript"
  association_name = "jumpbox-reboot-${each.key}"
  # Once a day at 10:00 UTC; the command itself retries every 15 minutes until 13:00 (State Manager accepts no hour
  # range such as 10-13, which the first apply found).
  schedule_expression = "cron(0 10 * * ? *)"
  # State Manager otherwise runs an association once when it is created or updated, at whatever hour that is: an apply
  # on a box's day would reboot it outside the window, perhaps mid-session. Only the scheduled run may reboot.
  apply_only_at_cron_interval = true
  max_concurrency             = "1"
  max_errors                  = "1"

  targets {
    key    = "InstanceIds"
    values = [each.value]
  }

  parameters = {
    executionTimeout = "11400"
    commands         = <<-CMD
      set -u
      if [ $(( $(date -u +%s) / 86400 % 2 )) -ne ${local.jumpbox_reboot_parity[each.key]} ]; then
        echo "not this box's day (the other admin box may restart today)"; exit 0
      fi
      other=${join(" ", [for name, id in local.jumpbox_update_ids : id if name != each.key])}
      if [ -z "$other" ]; then echo "no other admin box configured: not rebooting"; exit 0; fi
      # 13 attempts, 15 minutes apart: 10:00 to 13:00 UTC.
      for attempt in 1 2 3 4 5 6 7 8 9 10 11 12 13; do
        if [ "$attempt" -gt 1 ]; then sleep 900; fi
        if [ ! -f /var/run/reboot-required ]; then echo "no reboot required"; exit 0; fi
        if pgrep -f 'terraform-run-lock/terraform (plan|apply)' >/dev/null; then
          echo "attempt $attempt: a Terraform run is in progress"; continue
        fi
        state=$(aws ec2 describe-instance-status --region ${var.aws_region} --instance-ids $other \
          --query 'InstanceStatuses[0].[InstanceState.Name,InstanceStatus.Status,SystemStatus.Status]' --output text 2>/dev/null)
        if [ "$state" != "running	ok	ok" ]; then
          echo "attempt $attempt: the other admin box is not up and healthy ($${state:-unknown})"; continue
        fi
        # Take the Terraform run lock and hold it through the reboot: a run that starts after the checks above waits
        # for the lock and dies with the box, instead of being cut off mid-apply. If a run holds it, try again later.
        if ! flock -n -E 75 /var/lib/terraform-run-lock/lock true; then
          echo "attempt $attempt: a Terraform run holds the run lock"; continue
        fi
        echo "rebooting for: $(tr '\n' ' ' < /var/run/reboot-required.pkgs 2>/dev/null)"
        systemd-run --unit=jumpbox-reboot --collect flock -n /var/lib/terraform-run-lock/lock sh -c 'sleep 30; systemctl reboot'
        exit 0
      done
      echo "no safe moment between 10:00 and 13:00 UTC: not rebooting today (this box's next day tries again)"
    CMD
  }
}
