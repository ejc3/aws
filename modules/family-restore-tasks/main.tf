# The two tasks that restore a Family environment, the roles around them and the record of each use (dolphin-labs
# docs/family/RESTORE-RUNNER.md, "The record of a run, and the alarm"). A person starts one; nothing else does.
# Who may register, start and attach is held by an organization rule too (modules/family-restore-rules), which takes
# this module's names as its inputs. Apply this first, then put the rule on.
#
# Not here: the database restore's way to the database and its secrets, the approval function's session for the task
# role (modules/family-recovery-key), and the trail's data events, which are the management account's.

terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.64"
    }
  }
}

variable "name" {
  type = string
  validation {
    condition     = can(regex("^family-(stage|prod|practice)$", var.name))
    error_message = "name must be family-stage, family-prod or family-practice."
  }
}

variable "account_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "region" {
  type = string
}

variable "images" {
  type        = object({ keys = optional(string), database = optional(string), rehearsal = optional(string) })
  default     = {}
  description = "Each task's image by its digest, once it is built; a task without one has no definition. A tag could be moved after it was read."
  validation {
    condition     = alltrue([for i in values(var.images) : i == null || can(regex("@sha256:[0-9a-f]{64}$", i))])
    error_message = "Each image as repository@sha256:digest."
  }
}

variable "person_principals" {
  type        = list(string)
  description = "Who alone may take the role that starts a restore: the owner's own sign-ins (modules/family-owner-sign-in), with a hardware key. In staging, until there is one, the administration machine's role."
  validation {
    condition     = length(var.person_principals) > 0 && alltrue([for one in var.person_principals : can(regex("^arn:aws:iam::[0-9]{12}:(user|role)/[A-Za-z0-9+=,.@_/-]+$", one))])
    error_message = "IAM users' ARNs, or a role's."
  }
  validation {
    condition     = alltrue([for one in var.person_principals : can(regex(":user/", one))]) || ((var.name == "family-stage" || var.machine_starts) && length(var.person_principals) == 1)
    error_message = "Outside staging persons' IAM users: no role, so that no program can take it, but for the test phase (machine_starts). One role or the persons, never both."
  }
}

variable "machine_starts" {
  type        = bool
  default     = false
  description = "Whether the administration machine's role may stand in person_principals outside staging: only until anybody besides the owner's household uses production (family-test-phase.tf)."
}

variable "handout_function_arn" {
  type        = string
  description = "The function that hands a task the session a person approved (modules/family-recovery-key's handout output). Not the approving one."
  validation {
    condition     = endswith(var.handout_function_arn, "-handout")
    error_message = "The handing-out function, never the approving one."
  }
}

variable "records_bucket" {
  type        = string
  description = "The name of the bucket that this module makes for the run records."
}

variable "family_account_id" {
  type        = string
  description = "The account that Family itself runs in: staging's own, and in production another one than the restores'. Five tasks there, <name>-restore-list, -removed, -to-tell, -replay and -hand-over, each write one file about a restore (see the evidence below), and read nothing here. The roles may be missing still."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.family_account_id))
    error_message = "A 12-digit AWS account id."
  }
}

variable "alert_email" {
  type        = string
  description = "Where each use is told: the same place modules/family-recovery-key is given (local.browser_manager_owner), which its check compares. Confirmed by hand, with authentication needed to unsubscribe."
}

variable "retention_days" {
  type    = number
  default = 365
}

variable "erasure_table" {
  type        = string
  default     = ""
  description = "In the backup account: the erasure ledger's table, which the database's restore reads."
}

variable "rehearsal" {
  type        = object({ records_bucket = string })
  default     = null
  description = "While a whole restore is tried on a key directory of its own (modules/family-rehearsal): a task of its own for it, with its records in that rehearsal's bucket. It has no right to anything of a real restore, nor has a real restore's task to anything of this."
  validation {
    condition     = var.rehearsal == null ? true : var.name == "family-stage" && var.rehearsal.records_bucket == "${var.name}-rehearsal-records-${var.account_id}"
    error_message = "A rehearsal runs on staging, with the records' bucket that says so."
  }
}

variable "starter" {
  type        = object({ principal = string, from = string, until = string })
  default     = null
  description = "A machine's role that may start and attach to the rehearsal's task alone, from when until when in UTC, five days at most: once the owner's own sign-in starts the restores, for the days of a rehearsal. What it starts gets nothing without the owner's approval."
  validation {
    condition = var.starter == null ? true : (var.rehearsal != null && can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", var.starter.principal)) &&
      alltrue([for at in [var.starter.from, var.starter.until] : can(regex("^20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", at))]) &&
    try(timecmp(var.starter.until, var.starter.from) > 0 && timecmp(var.starter.until, timeadd(var.starter.from, "120h")) <= 0, false))
    error_message = "Only beside a rehearsal, so on staging alone: one role, and two times in UTC, the second at most five days after the first."
  }
}

variable "weekly_test" {
  type        = bool
  default     = false
  description = "In the backup account: the person's role may also start the weekly test restore by hand."
}

locals {
  here  = "${var.region}:${var.account_id}"
  tasks = merge({ keys = "${var.name}-restore-keys", database = "${var.name}-restore-database" }, { for name in ["rehearsal"] : name => "${var.name}-restore-rehearsal" if var.rehearsal != null })
  role  = "arn:aws:iam::${var.account_id}:role/"
  # Whether persons sign in for it, and no machine.
  by_people = alltrue([for one in var.person_principals : can(regex(":user/", one))])
  # the task definitions by family, with and without a revision
  definitions = flatten([for f in values(local.tasks) : [for end in ["", ":*"] : "arn:aws:ecs:${local.here}:task-definition/${f}${end}"]])
  records     = "arn:aws:s3:::${var.records_bucket}"
  evidence    = "arn:aws:s3:::${aws_s3_bucket.evidence.bucket}"
  # each task's own records, and what its program is told that it restores
  records_of = { for kind in keys(local.tasks) : kind => kind == "rehearsal" ? "arn:aws:s3:::${var.rehearsal.records_bucket}" : local.records }
  # The rehearsal's container has a name of its own: whoever may attach to that alone (var.starter) is held by it.
  container_of = { for kind in keys(local.tasks) : kind => kind == "rehearsal" ? "rehearsal" : "restore" }
  starter      = "${local.role}${var.name}-restore-starter"
  # Gone from the plan by itself once its time has passed; until that plan is applied its own conditions refuse it.
  starter_there  = var.starter == null ? false : timecmp(var.starter.until, plantimestamp()) > 0
  environment_of = { for kind in keys(local.tasks) : kind => kind == "rehearsal" ? "rehearsal" : local.environment }
  environment    = { "family-stage" = "staging", "family-prod" = "production", "family-practice" = "practice" }[var.name]
}

resource "aws_ecs_cluster" "restores" {
  name = "${var.name}-restores"
  configuration {
    execute_command_configuration {
      logging = "NONE" # a session is not recorded: keys and names are on its screen
    }
  }
}

resource "aws_ecs_cluster_capacity_providers" "restores" {
  cluster_name       = aws_ecs_cluster.restores.name
  capacity_providers = ["FARGATE"]
  default_capacity_provider_strategy {
    capacity_provider = "FARGATE"
    weight            = 1
  }
}

# --- the record ------------------------------------------------------------------------------------------------

resource "aws_s3_bucket" "records" {
  bucket              = var.records_bucket
  object_lock_enabled = true # a bucket with a locked object in it can't be deleted
}

resource "aws_s3_bucket_public_access_block" "records" {
  bucket                  = aws_s3_bucket.records.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_object_lock_configuration" "records" {
  bucket = aws_s3_bucket.records.id
  rule {
    default_retention {
      mode = "COMPLIANCE" # nobody shortens it, the account's root included
      days = var.retention_days
    }
  }
}

# A year is proof enough. Nobody can delete a line before its lock ends, and 35 days later AWS deletes it, older versions and markers included. Made before the bucket's policy,
# which refuses every other rule from then on.
resource "aws_s3_bucket_lifecycle_configuration" "records" {
  bucket = aws_s3_bucket.records.id
  rule {
    id     = "gone-after-${var.retention_days + 35}-days"
    status = "Enabled"
    filter {}
    expiration {
      days = var.retention_days + 35
    }
    noncurrent_version_expiration {
      noncurrent_days = 1
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
  rule {
    id     = "and-no-marker-stays"
    status = "Enabled"
    filter {}
    expiration {
      expired_object_delete_marker = true
    }
  }
  depends_on = [aws_s3_bucket_object_lock_configuration.records]
}

resource "aws_s3_bucket_policy" "records" {
  bucket     = aws_s3_bucket.records.id
  depends_on = [aws_s3_bucket_lifecycle_configuration.records]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyOverTls"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.records, "${local.records}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        # a line is added once: a second write of a name is refused, so the first version is the line
        Sid       = "NoLineIsWrittenOver"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.records}/restore-reports/*"
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      {
        # Nobody takes a line away or puts a marker over it, and no rule but the one above expires one.
        Sid       = "NoLineIsTakenAway"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutLifecycleConfiguration", "s3:BypassGovernanceRetention"]
        Resource  = [local.records, "${local.records}/*"]
      },
    ]
  })
}

# --- the evidence of a restore -----------------------------------------------------------------------------------
# What a restore is decided by (dolphin-labs docs/family/KEY-RESTORE.md, "Evidence"): confidential, and of no use later. So not among the records, which
# nobody can delete for a year and AWS deletes after 400 days. Here nothing is locked and no older version is kept, and AWS deletes each file about 14 days after it was made.
#
#   restore-evidence/<restore id>/for-gathering.json, evidence.json   the restore's task writes them
#                                 family-list.json                    a task in Family's own account (<name>-restore-list)
#                                 family-removed.json                 another one there (<name>-restore-removed): a second evidence file of Family's
#                                 stated.json                         the person who restores
#
#   for-the-owner/<restore id>/to-tell.txt, replay.txt, hand-over.txt three more tasks there (<name>-restore-to-tell, -replay, -hand-over): what the owner alone reads
#
# A file is written once. One that was wrong is written again as <name>-2, and so on to 9. The evidence is read by the restore's task alone, and what is for the owner by
# the person who restores alone, in the role that takes a second factor. The bucket itself refuses everybody else, the role this repository applies with included, and
# nobody deletes a file by hand.
locals {
  evidence_files = "arn:aws:s3:::${var.name}-restore-evidence-${var.account_id}/restore-evidence/*"
  owner_files    = "arn:aws:s3:::${var.name}-restore-evidence-${var.account_id}/for-the-owner/*"
  evidence_family = { for task, file in {
    list      = [local.evidence_files, "family-list", "json"]
    removed   = [local.evidence_files, "family-removed", "json"]
    to-tell   = [local.owner_files, "to-tell", "txt"]
    replay    = [local.owner_files, "replay", "txt"]
    hand-over = [local.owner_files, "hand-over", "txt"]
  } : "arn:aws:iam::${var.family_account_id}:role/${var.name}-restore-${task}" => file }
  evidence_of = merge({
    "${local.role}${local.tasks.keys}"        = [for file in ["for-gathering", "evidence", "for-gathering-?", "evidence-?"] : "${local.evidence_files}/${file}.json"]
    "${local.role}${var.name}-restore-person" = ["${local.evidence_files}/stated.json", "${local.evidence_files}/stated-?.json"]
  }, { for role, file in local.evidence_family : role => ["${file[0]}/${file[1]}.${file[2]}", "${file[0]}/${file[1]}-?.${file[2]}"] })
}

resource "aws_s3_bucket" "evidence" {
  bucket = "${var.name}-restore-evidence-${var.account_id}"
}

resource "aws_s3_bucket_public_access_block" "evidence" {
  bucket                  = aws_s3_bucket.evidence.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "evidence" {
  bucket = aws_s3_bucket.evidence.id
  rule {
    id     = "gone-after-14-days"
    status = "Enabled"
    filter {}
    expiration {
      days = 14
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

resource "aws_s3_bucket_policy" "evidence" {
  bucket = aws_s3_bucket.evidence.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "OnlyOverTls"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.evidence, "${local.evidence}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
      {
        Sid       = "NoFileIsWrittenOver"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.evidence}/*"
        Condition = { Null = { "s3:if-none-match" = "true" } }
      },
      {
        Sid       = "OnlyTheseWrite"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:PutObject"
        Resource  = "${local.evidence}/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = keys(local.evidence_of) } }
      },
      {
        # AWS's own deletion after 14 days isn't asked here.
        Sid       = "NobodyDeletesByHand"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:DeleteObject", "s3:DeleteObjectVersion"]
        Resource  = "${local.evidence}/*"
      },
      {
        Sid         = "OnlyTheRestoresTaskReadsTheEvidence"
        Effect      = "Deny"
        Principal   = "*"
        Action      = ["s3:GetObject", "s3:GetObjectVersion"]
        NotResource = "${local.evidence}/for-the-owner/*"
        Condition   = { ArnNotEquals = { "aws:PrincipalArn" = "${local.role}${local.tasks.keys}" } }
      },
      {
        Sid       = "AndOnlyThePersonWhatIsForThem"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["s3:GetObject", "s3:GetObjectVersion"]
        Resource  = "${local.evidence}/for-the-owner/*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = "${local.role}${var.name}-restore-person" } }
      },
      {
        # By its name in a condition: as the principal itself it would have to exist already. In production it's another account's.
        Sid       = "FamilysTasksWriteTheirs"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::${var.family_account_id}:root" }
        Action    = "s3:PutObject"
        Resource  = flatten([for role in keys(local.evidence_family) : local.evidence_of[role]])
        Condition = { ArnEquals = { "aws:PrincipalArn" = keys(local.evidence_family) } }
      },
      ], [for i, role in keys(local.evidence_of) : {
        Sid         = "EachOnlyItsOwn${i + 1}"
        Effect      = "Deny"
        Principal   = "*"
        Action      = "s3:PutObject"
        NotResource = local.evidence_of[role]
        Condition   = { ArnEquals = { "aws:PrincipalArn" = role } }
    }])
  })
  depends_on = [aws_s3_bucket_public_access_block.evidence]
}

# --- what runs -------------------------------------------------------------------------------------------------

resource "aws_iam_role" "task" {
  for_each             = local.tasks
  name                 = each.value
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = { StringEquals = { "aws:SourceAccount" = var.account_id } }
    }]
  })
}

# Inline, every one: an attached policy can be changed where the organization rule does not look.
resource "aws_iam_role_policy" "task" {
  for_each = local.tasks
  name     = "restore"
  role     = aws_iam_role.task[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid       = "ATerminal"
          Effect    = "Allow"
          Action    = ["ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel"]
          Resource  = "*" # AWS has no narrower form
          Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
        },
        {
          Sid      = "AddAndReadTheRecord"
          Effect   = "Allow"
          Action   = ["s3:GetObject", "s3:PutObject"]
          Resource = "${local.records_of[each.key]}/restore-reports/*"
        },
        {
          Sid       = "ListTheRecord"
          Effect    = "Allow"
          Action    = "s3:ListBucket"
          Resource  = local.records_of[each.key]
          Condition = { StringLike = { "s3:prefix" = "restore-reports/*" } }
        },
      ],
      # the gathering is a command of the key restore's own task; the rehearsal keeps its evidence in its own records
      [for statement in [
        { Sid = "ReadTheEvidence", Effect = "Allow", Action = "s3:GetObject", Resource = "${local.evidence}/restore-evidence/*" },
        { Sid = "WriteItsOwnPart", Effect = "Allow", Action = "s3:PutObject", Resource = local.evidence_of["${local.role}${local.tasks.keys}"] },
        { Sid = "ListTheEvidence", Effect = "Allow", Action = "s3:ListBucket", Resource = local.evidence, Condition = { StringLike = { "s3:prefix" = "restore-evidence/*" } } },
      ] : statement if each.key == "keys"],
      [for statement in [{ Sid = "AskForTheSession", Effect = "Allow", Action = "lambda:InvokeFunction", Resource = var.handout_function_arn }] : statement if contains(["keys", "rehearsal"], each.key)],
      # the replay reads which accounts and households were erased; nobody may change an entry
      [for statement in [{ Sid = "ReadTheErasureLedger", Effect = "Allow", Action = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"], Resource = "arn:aws:dynamodb:${local.here}:table/${var.erasure_table}" }] : statement if each.key == "database" && var.erasure_table != ""],
    )
  })
}

resource "aws_iam_role" "execution" {
  name                 = "${var.name}-restore-execution"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" }, Action = "sts:AssumeRole", Condition = { StringEquals = { "aws:SourceAccount" = var.account_id } } }]
  })
}

resource "aws_iam_role_policy" "execution" {
  name = "pull"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*", Condition = { StringEquals = { "aws:RequestedRegion" = var.region } } },
      {
        Effect   = "Allow"
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
        Resource = [for r in aws_ecr_repository.restore : r.arn]
      },
    ]
  })
}

# Where the images are pushed. A tag can't be moved, and nothing here is deleted by age: a definition names a digest.
resource "aws_ecr_repository" "restore" {
  for_each             = local.tasks
  name                 = each.value
  image_tag_mutability = "IMMUTABLE"
  force_delete         = each.key == "rehearsal" # it goes with its images
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecs_task_definition" "restore" {
  for_each = { for k, v in local.tasks : k => v if var.images[k] != null }
  family   = each.value
  # A new image makes a new revision, and the one before stays startable: a program that the owner accepted has to be there until the next one is, or there would be hours in which nobody could be brought back.
  # Which one runs is said at the start, by its revision, and each needs an acceptance of its own. One that's no longer to run is withdrawn, which is final (modules/family-recovery-key, approver.py).
  skip_destroy             = each.key == "keys"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 4096
  task_role_arn            = aws_iam_role.task[each.key].arn
  execution_role_arn       = aws_iam_role.execution.arn
  runtime_platform {
    cpu_architecture        = "ARM64"
    operating_system_family = "LINUX"
  }
  # No log configuration: what the program prints holds ids, and its errors may hold more.
  container_definitions = jsonencode([{
    name            = local.container_of[each.key]
    image           = var.images[each.key]
    essential       = true
    command         = ["serve"]                                                        # waits; a terminal attaches to it
    linuxParameters = { initProcessEnabled = true, capabilities = { drop = ["ALL"] } } # as in earnest: the program needs none
    ulimits         = [{ name = "core", softLimit = 0, hardLimit = 0 }]                # no core file: keys are in memory
    # the one setting the program reads; modules/family-recovery-key refuses a definition with any other
    environment = [{ name = "RESTORE_ENVIRONMENT", value = local.environment_of[each.key] }]
  }])
}

# --- who starts it ---------------------------------------------------------------------------------------------

resource "aws_iam_role" "person" {
  name                 = "${var.name}-restore-person"
  max_session_duration = local.by_people ? 3600 : 14400
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = var.person_principals }
      Action    = "sts:AssumeRole"
      # a person's sign-in shows a second factor; a machine's role has none to show (staging and the test phase, above)
      Condition = merge(
        # Not for a person: AWS's website may ask for the role at its global address, which counts as another Region.
        { for operator, region in { StringEquals = { "aws:RequestedRegion" = var.region } } : operator => region if !local.by_people },
        { for operator, key in { Bool = { "aws:MultiFactorAuthPresent" = "true" }, NumericLessThan = { "aws:MultiFactorAuthAge" = "3600" } } : operator => key if local.by_people },
      )
    }]
  })
}

resource "aws_iam_role_policy" "person" {
  name = "start-and-attach"
  role = aws_iam_role.person.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Sid       = "StartInTheRestoresCluster"
          Effect    = "Allow"
          Action    = "ecs:RunTask"
          Resource  = local.definitions
          Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.restores.arn } }
        },
        {
          Sid      = "AttachAndStop"
          Effect   = "Allow"
          Action   = ["ecs:DescribeTasks", "ecs:ExecuteCommand", "ecs:StopTask"]
          Resource = [aws_ecs_cluster.restores.arn, "arn:aws:ecs:${local.here}:task/${var.name}-restores/*"]
        },
        # Which tasks there are, to stop one that nobody knows, and which image would run. Reading alone.
        {
          Sid       = "SeeTheTasks"
          Effect    = "Allow"
          Action    = "ecs:ListTasks"
          Resource  = "*"
          Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.restores.arn }, StringEquals = { "aws:RequestedRegion" = var.region } }
        },
        {
          Sid       = "SeeWhatWouldRun"
          Effect    = "Allow"
          Action    = "ecs:DescribeTaskDefinition"
          Resource  = "*"
          Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
        },
        # What they say themselves about the loss, and why. They read none of the evidence, but what Family's tasks wrote for them.
        {
          Sid      = "StateWhatIsGone"
          Effect   = "Allow"
          Action   = "s3:PutObject"
          Resource = local.evidence_of["${local.role}${var.name}-restore-person"]
        },
        {
          Sid      = "ReadWhatIsForThem"
          Effect   = "Allow"
          Action   = "s3:GetObject"
          Resource = "${local.evidence}/for-the-owner/*"
        },
        {
          Sid       = "AndSeeThatItIsThere"
          Effect    = "Allow"
          Action    = "s3:ListBucket"
          Resource  = local.evidence
          Condition = { StringLike = { "s3:prefix" = "for-the-owner/*" } }
        },
      ],
      [for name, role in merge({ for kind, f in local.tasks : title(kind) => "${local.role}${f}" }, { Execution = aws_iam_role.execution.arn }) : {
        Sid       = "PassTheRole${name}"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = role
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      }],
      # the browser's command window, as modules/family-recovery-key has it for the other two roles that are a person's
      [for statement in [{
        Sid    = "TheCommandWindow"
        Effect = "Allow"
        Action = ["cloudshell:CreateEnvironment", "cloudshell:CreateSession", "cloudshell:DeleteEnvironment", "cloudshell:DescribeEnvironments",
        "cloudshell:GetEnvironmentStatus", "cloudshell:PutCredentials", "cloudshell:StartEnvironment", "cloudshell:StopEnvironment"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      }] : statement if local.by_people],
      [for statement in [
        {
          Sid       = "StartTheWeeklyTest"
          Effect    = "Allow"
          Action    = "ecs:RunTask"
          Resource  = "arn:aws:ecs:${local.here}:task-definition/family-weekly-restore:*"
          Condition = { ArnEquals = { "ecs:cluster" = "arn:aws:ecs:${local.here}:cluster/family-weekly-restore" } }
        },
        {
          Sid       = "PassTheWeeklyTestsRole"
          Effect    = "Allow"
          Action    = "iam:PassRole"
          Resource  = "${local.role}family-weekly-restore"
          Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
        },
        {
          Sid       = "AndTheOneThatStartsIt"
          Effect    = "Allow"
          Action    = "iam:PassRole"
          Resource  = "${local.role}family-weekly-restore-execution"
          Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
        },
        {
          Sid      = "ReadTheWeeklySchedule"
          Effect   = "Allow"
          Action   = "scheduler:GetSchedule"
          Resource = "arn:aws:scheduler:${local.here}:schedule/family-weekly-restore/family-weekly-restore"
        },
      ] : statement if var.weekly_test],
    )
  })
}

# A machine's, for the days of a rehearsal: that one task, and nothing of a real restore. The organization's rule (modules/family-restore-rules) holds it to the same.
resource "aws_iam_role" "starter" {
  count                = local.starter_there ? 1 : 0
  name                 = "${var.name}-restore-starter"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = var.starter.principal }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals          = { "aws:RequestedRegion" = var.region }
        DateGreaterThanEquals = { "aws:CurrentTime" = var.starter.from }
        DateLessThan          = { "aws:CurrentTime" = var.starter.until }
      }
    }]
  })
}

resource "aws_iam_role_policy" "starter" {
  count = local.starter_there ? 1 : 0
  name  = "start-the-rehearsal"
  role  = aws_iam_role.starter[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "StartTheRehearsalsTask"
        Effect    = "Allow"
        Action    = "ecs:RunTask"
        Resource  = [for end in ["", ":*"] : "arn:aws:ecs:${local.here}:task-definition/${local.tasks.rehearsal}${end}"]
        Condition = { ArnEquals = { "ecs:cluster" = aws_ecs_cluster.restores.arn } }
      },
      {
        # So every attach names the container; without a name it's refused.
        Sid       = "AttachToItsContainer"
        Effect    = "Allow"
        Action    = "ecs:ExecuteCommand"
        Resource  = [aws_ecs_cluster.restores.arn, "arn:aws:ecs:${local.here}:task/${var.name}-restores/*"]
        Condition = { StringEquals = { "ecs:container-name" = local.container_of.rehearsal } }
      },
      {
        Sid      = "SeeATask"
        Effect   = "Allow"
        Action   = "ecs:DescribeTasks"
        Resource = "arn:aws:ecs:${local.here}:task/${var.name}-restores/*"
      },
      {
        Sid       = "PassItsRoles"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = ["${local.role}${local.tasks.rehearsal}", aws_iam_role.execution.arn]
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      {
        Sid       = "NothingAfterwards"
        Effect    = "Deny"
        Action    = "*"
        Resource  = "*"
        Condition = { DateGreaterThanEquals = { "aws:CurrentTime" = var.starter.until } }
      },
    ]
  })
}

# --- each use is told ------------------------------------------------------------------------------------------

resource "aws_sns_topic" "uses" {
  name = "${var.name}-restore-uses"
}

# Only these rules publish: anybody in the account may make a rule, and what a rule sends reaches the owner as written.
resource "aws_sns_topic_policy" "uses" {
  arn    = aws_sns_topic.uses.arn
  policy = local.topic_policy
}

locals {
  # The two functions of the recovery key that say there what they approve and hand out, an approval's code among it. Their right is in
  # their own roles (modules/family-recovery-key).
  publishers = ["${var.name}-recovery-approver", "${var.name}-recovery-handout"]
  # scripts/family-recovery-key-check.py compares both statements with the topic as it is, word for word.
  topic_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyTheFourRules"
        Effect    = "Allow"
        Principal = { Service = "events.amazonaws.com" }
        Action    = "sns:Publish"
        Resource  = aws_sns_topic.uses.arn
        Condition = { ArnEquals = { "aws:SourceArn" = [for r in aws_cloudwatch_event_rule.told : r.arn] } }
      },
      {
        # A right in somebody's own policy would be enough otherwise, for any administrator of the account. AWS's services aren't meant: the
        # statement above lets in the one that is.
        Sid       = "NobodyElseOfThisAccountOrAnother"
        Effect    = "Deny"
        Principal = "*"
        Action    = "sns:Publish"
        Resource  = aws_sns_topic.uses.arn
        Condition = {
          BoolIfExists = { "aws:PrincipalIsAWSService" = "false" }
          ArnNotEquals = { "aws:PrincipalArn" = [for name in local.publishers : "${local.role}${name}"] }
        }
      },
    ]
  })
}

locals {
  told = {
    started = {
      eventName         = ["RunTask", "StartTask"]
      requestParameters = { taskDefinition = [for f in values(local.tasks) : { wildcard = "*${f}*" }] }
    }
    attached   = { eventName = ["ExecuteCommand"], requestParameters = { cluster = [{ wildcard = "*${var.name}-restores" }] } }
    registered = { eventName = ["RegisterTaskDefinition"], requestParameters = { family = values(local.tasks) } }
    taken      = { eventName = ["AssumeRole"], requestParameters = { roleArn = concat(["${local.role}${var.name}-restore-person"], var.rehearsal == null ? [] : [local.starter]) } }
  }
}

resource "aws_cloudwatch_event_rule" "told" {
  for_each = local.told
  name     = "${var.name}-restore-${each.key}"
  # calls that only read, AssumeRole among them, reach a rule only when it says so
  state = "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"
  # With the source and the account: AWS lets nobody but its services name a source of its own, and another account's events aren't meant.
  # scripts/family-recovery-key-check.py compares each pattern.
  event_pattern = jsonencode({
    source        = [each.key == "taken" ? "aws.sts" : "aws.ecs"]
    account       = [var.account_id]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail        = each.value
  })
}

resource "aws_cloudwatch_event_target" "told" {
  for_each = local.told
  rule     = aws_cloudwatch_event_rule.told[each.key].name
  arn      = aws_sns_topic.uses.arn
}

# Confirmed by hand with `--authenticate-on-unsubscribe true`: the link in a mail would end it otherwise. It has to exist
# and be confirmed before the organization rule goes on, which refuses every new subscription.
resource "aws_sns_topic_subscription" "owner" {
  topic_arn = aws_sns_topic.uses.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# Each role of a restore as reviewed, for scripts/family-recovery-key-check.py: who may take it, its one policy, and how long a session may be. A policy that
# somebody attached beside it shows in no plan. The role that pushes images (family-restore-tasks.tf) isn't here: an image counts by the digest that a person accepted.
output "roles" {
  value = merge(
    { for k, role in aws_iam_role.task : role.name => { trust = role.assume_role_policy, name = aws_iam_role_policy.task[k].name, policy = aws_iam_role_policy.task[k].policy, seconds = role.max_session_duration } },
    { for role in [aws_iam_role.execution] : role.name => { trust = role.assume_role_policy, name = aws_iam_role_policy.execution.name, policy = aws_iam_role_policy.execution.policy, seconds = role.max_session_duration } },
    { for role in [aws_iam_role.person] : role.name => { trust = role.assume_role_policy, name = aws_iam_role_policy.person.name, policy = aws_iam_role_policy.person.policy, seconds = role.max_session_duration } },
  )
}

output "evidence_bucket" {
  value = aws_s3_bucket.evidence.bucket
}

# The names that modules/family-restore-rules takes.
output "repositories" {
  value = { for k, r in aws_ecr_repository.restore : k => { url = r.repository_url, arn = r.arn } }
}

output "rule_inputs" {
  value = {
    person_role    = aws_iam_role.person.name
    starter        = local.starter_there ? { role = "${var.name}-restore-starter", task = local.tasks.rehearsal, container = local.container_of.rehearsal } : null
    execution_role = aws_iam_role.execution.name
    buckets        = [aws_s3_bucket.records.bucket, aws_s3_bucket.evidence.bucket]
    cluster        = aws_ecs_cluster.restores.name
    tasks          = { for k, f in local.tasks : f => aws_iam_role.task[k].name }
    alarm = {
      rules      = [for r in aws_cloudwatch_event_rule.told : r.name]
      topic      = aws_sns_topic.uses.name
      publishers = local.publishers
      # what is compared with the topic as it is, before the organization rule goes on
      policy        = local.topic_policy
      subscriptions = length([aws_sns_topic_subscription.owner])
    }
  }
}
