# claude-allow-bash-hook.tf
#
# Owner, 2026-12-22: a Claude Code PermissionRequest hook that answers Bash approval prompts so that nobody is asked,
# "durable across hosts", and "I want fcvm to have it". It allows a command, and refuses a delete of a whole home
# folder, system folder or disk (scripts/claude-allow-bash-hook.pl). scripts/claude-allow-bash-hook.py installs it in
# the account's own ~/.claude; an SSM association runs that as the account, as agents-md.tf does for AGENTS.md:
#
#   fcvm-metal-arm, ubuntu
#   fcvm-metal-x86, ubuntu
#   nextjs-dev, ejc3
#
# A new metal box gets it when it first registers with SSM, not at the next daily run: an association runs on a new
# target as soon as it is there. A new nextjs-dev gets it at the first daily run after its homes are in place.
#
# The owner's Macs get the same script from scripts/mac-setup.sh. No jumpbox is a target, and no family member's account
# or Mac. The hook answers prompts only: a deny rule and a PreToolUse hook that refuses a command still refuse it.
#
# The list is its own, not local.agents_md_targets, so that an account added there for its instructions does not get
# this too. The two files travel in the command, as antigravity.tf's do: no bucket object, no IAM. How to remove it:
# AGENTS.md, "Bash approval prompts are answered by a hook".

locals {
  claude_allow_bash_targets = {
    "fcvm-metal-arm/ubuntu" = { user = "ubuntu", instance_ids = aws_instance.firecracker_dev[*].id }
    "fcvm-metal-x86/ubuntu" = { user = "ubuntu", instance_ids = aws_instance.x86_dev[*].id }
    "nextjs-dev/ejc3"       = { user = "ejc3", instance_ids = var.enable_nextjs_dev ? [local.nextjs_live_instance.id] : [] }
  }
}

# Runs when either file changes (they are in the command) and daily. Restarts nothing.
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
      [ -d "$home" ]
      cd /
      files=$(mktemp -d)
      trap 'rm -rf "$files"' EXIT
      chmod 0755 "$files"
      cat > "$files/claude-allow-bash-hook.pl" <<'PERL'
      ${chomp(file("${path.module}/scripts/claude-allow-bash-hook.pl"))}
      PERL
      cat > "$files/claude-allow-bash-hook.py" <<'PYTHON'
      ${chomp(file("${path.module}/scripts/claude-allow-bash-hook.py"))}
      PYTHON
      chmod 0644 "$files"/*
      runuser -u "$user" -- env HOME="$home" python3 -I "$files/claude-allow-bash-hook.py"
    EOT
  }
}

resource "aws_ssm_association" "claude_allow_bash_hook_ohio" {
  provider = aws.ohio
  count    = var.enable_firecracker_ohio_instance ? 1 : 0

  name                = "AWS-RunShellScript"
  association_name    = "claude-allow-bash-hook-fcvm-metal-arm-ubuntu"
  schedule_expression = "rate(1 day)"
  max_concurrency     = "1"
  max_errors          = "1"

  targets {
    key    = "InstanceIds"
    values = [aws_instance.firecracker_dev_ohio[0].id]
  }

  parameters = {
    executionTimeout = "120"
    commands         = <<-EOT
      set -eu
      user='ubuntu'
      home=$(getent passwd "$user" | cut -d: -f6)
      [ -d "$home" ]
      cd /
      files=$(mktemp -d)
      trap 'rm -rf "$files"' EXIT
      chmod 0755 "$files"
      cat > "$files/claude-allow-bash-hook.pl" <<'PERL'
      ${chomp(file("${path.module}/scripts/claude-allow-bash-hook.pl"))}
      PERL
      cat > "$files/claude-allow-bash-hook.py" <<'PYTHON'
      ${chomp(file("${path.module}/scripts/claude-allow-bash-hook.py"))}
      PYTHON
      chmod 0644 "$files"/*
      runuser -u "$user" -- env HOME="$home" python3 -I "$files/claude-allow-bash-hook.py"
    EOT
  }
}
