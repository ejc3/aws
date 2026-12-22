# claude-allow-bash-hook.tf
#
# Owner, 2026-12-22: a Claude Code PermissionRequest hook that answers "allow" to every Bash approval prompt, "durable
# across hosts". scripts/claude-allow-bash-hook.py adds it to the account's own ~/.claude/settings.json; an SSM
# association runs that script as the account, as agents-md.tf does for AGENTS.md, so a rebuilt box gets the hook back:
#
#   fcvm-metal-arm, ubuntu
#   nextjs-dev, ejc3
#
# The owner's Macs get the same script from scripts/mac-setup.sh. No jumpbox is a target, and no family member's account
# or Mac. The hook answers prompts only: a deny rule and a PreToolUse hook that refuses a command still refuse it.
#
# The list is its own, not local.agents_md_targets, so that an account added there for its instructions does not get
# this too. The script travels in the command, as antigravity.tf's does: no bucket object, no IAM. How to remove it:
# AGENTS.md, "Bash approval prompts are answered by a hook".

locals {
  claude_allow_bash_targets = {
    "fcvm-metal-arm/ubuntu" = { user = "ubuntu", instance_ids = aws_instance.firecracker_dev[*].id }
    "nextjs-dev/ejc3"       = { user = "ejc3", instance_ids = var.enable_nextjs_dev ? [local.nextjs_live_instance.id] : [] }
  }
}

# Runs when the script changes (it is in the command) and daily. Restarts nothing.
resource "aws_ssm_association" "claude_allow_bash_hook" {
  for_each = { for k, v in local.claude_allow_bash_targets : k => v if length(v.instance_ids) > 0 }

  name                = "AWS-RunShellScript"
  association_name    = "claude-allow-bash-hook-${replace(each.key, "/", "-")}"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = each.value.instance_ids
  }

  parameters = {
    executionTimeout = "120"
    commands         = <<-EOT
      set -eu
      user='${each.value.user}'
      home=$(getent passwd "$user" | cut -d: -f6)
      [ -n "$home" ] && [ -d "$home" ]
      cd /
      runuser -u "$user" -- env HOME="$home" python3 -I - <<'HOOK'
      ${chomp(file("${path.module}/scripts/claude-allow-bash-hook.py"))}
      HOOK
    EOT
  }
}
