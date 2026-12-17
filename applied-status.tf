# applied-status.tf
#
# A non-secret answer to "is main applied?" for the dev boxes.
#
# Dev boxes deliberately cannot read Terraform state or its lock table: state holds
# credentials (the dev-hop private key, provider tokens) and these boxes run agents with
# permission prompts disabled. Instead scripts/publish-applied-status.sh runs a full
# plan from an initialized, clean origin/main checkout on a jumpbox and publishes
# what it found. The PR watcher and the repo's Stop hook use that command.
#
#   aws ssm get-parameter --region us-west-1 --name /infra/applied-status \
#     --query Parameter.Value --output text
#
#   {"main":"<sha>","subject":"...","plan":"clean|pending|error","pending_count":N,
#    "pending":["<address> <action>",...],"checked_at":"<UTC>"}
#
# A merged PR is applied when its merge commit is an ancestor of "main" and "plan" is
# "clean". Terraform owns the parameter; the jumpbox writes its value, so value is ignored.

# Not /aws-...: SSM reserves parameter names that start with "aws" or "ssm".
resource "aws_ssm_parameter" "applied_status" {
  name        = "/infra/applied-status"
  description = "Non-secret result of the jumpbox's last full plan of origin/main (see applied-status.tf)"
  type        = "String"
  tier        = "Standard"
  value       = jsonencode({ plan = "unpublished" })

  lifecycle {
    ignore_changes = [value]
  }
}

locals {
  # Metric values (GitHubAppRunner's OldestQueuedSeconds and the Mac pool's MacQueuedSeconds and MacRunner*, #1270), so a
  # dev box can tell a queue's age and whether a runner is offline. Read-only numbers; no resource scope exists. Not in
  # dev_box_deploy_status_statements: dev-server-role's inline policy is at IAM's 10,240-byte limit (the apply of #1276
  # was refused), so it is in assume-constellation-terraform there (constellation-account.tf) and in nextjs-dev's own.
  dev_box_read_metrics_statement = {
    Sid      = "ReadMetrics"
    Effect   = "Allow"
    Action   = ["cloudwatch:GetMetricData", "cloudwatch:GetMetricStatistics", "cloudwatch:ListMetrics"]
    Resource = ["*"]
  }

  # The daily CI cost pass (#1291, #1293): the account's billed cost and its budgets, read only. Cost Explorer has no
  # resource-level permissions. For fcvm-arm (pinned to its instance) and the owner's container; every member container
  # is denied it again (OwnerOnlyRoles, nextjs-ct-user-data.tf).
  dev_box_read_cost_statement = {
    Sid      = "ReadCost"
    Effect   = "Allow"
    Action   = ["ce:GetCostAndUsage", "ce:GetDimensionValues", "ce:GetTags", "budgets:ViewBudget"]
    Resource = ["*"]
  }

  # Read-only views that let a dev box confirm a deploy without state or secret access.
  # Each returns metadata only. Deliberately excluded because their responses can carry
  # credentials: Terraform state and its lock table, Lambda configuration (environment
  # variables), log reads, launch-template or instance user data, and every other SSM
  # parameter or secret.
  dev_box_deploy_status_statements = concat([
    {
      Sid      = "ReadAppliedStatus"
      Effect   = "Allow"
      Action   = ["ssm:GetParameter"]
      Resource = [aws_ssm_parameter.applied_status.arn]
    },
    {
      # Which region `pbox` launches in (ohio-pbox.tf), and the nightly spot survey its menu shows (pbox-spot-survey.tf):
      # region names, placement scores and spot prices, no secret.
      Sid      = "ReadParallelBoxRegion"
      Effect   = "Allow"
      Action   = ["ssm:GetParameter"]
      Resource = [aws_ssm_parameter.parallel_box_region.arn, aws_ssm_parameter.pbox_spot.arn]
    },
    {
      # Alarm definitions and states, e.g. fleet-backup-copies-missing. No resource scope.
      Sid      = "ReadAlarmStates"
      Effect   = "Allow"
      Action   = ["cloudwatch:DescribeAlarms"]
      Resource = ["*"]
    },
    {
      # Backup and copy job metadata: resource, state, timestamps. No resource scope.
      Sid      = "ReadBackupJobStatus"
      Effect   = "Allow"
      Action   = ["backup:ListBackupJobs", "backup:ListCopyJobs"]
      Resource = ["*"]
    },
    ], var.enable_github_runner ? [
    {
      # Table schema and item count only; no GetItem, Query or Scan.
      Sid      = "DescribeRunnerRegistrationTable"
      Effect   = "Allow"
      Action   = ["dynamodb:DescribeTable"]
      Resource = [aws_dynamodb_table.runner_registration[0].arn]
    },
    {
      # Schedule only. ListTargetsByRule is left out: target input can carry data.
      Sid      = "DescribeRunnerCleanupSchedule"
      Effect   = "Allow"
      Action   = ["events:DescribeRule"]
      Resource = [aws_cloudwatch_event_rule.runner_cleanup[0].arn]
    },
  ] : [])
}
