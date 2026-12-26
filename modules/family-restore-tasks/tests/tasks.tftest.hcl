# Mocked plans: nothing is called in AWS.
mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111111111111:role/mock" }
  }
  mock_resource "aws_ecs_cluster" {
    defaults = { arn = "arn:aws:ecs:us-west-1:111111111111:cluster/family-stage-restores" }
  }
  mock_resource "aws_vpc_endpoint" {
    defaults = { dns_entry = [{ dns_name = "vpce-example.dynamodb.us-west-2.vpce.amazonaws.com", hosted_zone_id = "ZEXAMPLE" }] }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-west-1:111111111111:family-stage-restore-uses" }
  }
}

variables {
  name                 = "family-stage"
  account_id           = "111111111111"
  region               = "us-west-1"
  images               = { keys = "r.example/keys@sha256:0000000000000000000000000000000000000000000000000000000000000000", database = "r.example/db@sha256:1111111111111111111111111111111111111111111111111111111111111111" }
  person_principals    = ["arn:aws:iam::222222222222:user/example-person"]
  handout_function_arn = "arn:aws:lambda:us-west-1:111111111111:function:example-recovery-handout"
  records_bucket       = "example-restore-records"
  family_account_id    = "333333333333"
  availability_zone    = "us-west-1a"
  alert_email          = "owner@example.com"
}

run "no_task_writes_a_log" {
  command = apply
  assert {
    condition     = alltrue([for d in aws_ecs_task_definition.restore : !strcontains(d.container_definitions, "logConfiguration")])
    error_message = "A restore task must have no log."
  }
  assert {
    condition     = alltrue([for d in aws_ecs_task_definition.restore : jsondecode(d.container_definitions)[0].environment == [{ name = "RESTORE_ENVIRONMENT", value = "staging" }]])
    error_message = "The one setting the program reads, and no other."
  }
  assert {
    condition     = alltrue([for d in aws_ecs_task_definition.restore : strcontains(d.container_definitions, "\"name\":\"core\"")])
    error_message = "A restore task must not be able to write a core file."
  }
  assert {
    condition     = aws_ecs_cluster.restores.configuration[0].execute_command_configuration[0].logging == "NONE"
    error_message = "A session must not be recorded."
  }
}

run "who_starts_cannot_say_what_runs" {
  command = apply
  assert {
    condition     = !strcontains(aws_iam_role_policy.person.policy, "RegisterTaskDefinition") && !strcontains(aws_iam_role_policy.person.policy, "PutParameter")
    error_message = "The person's role must not register a task definition or set the image."
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.person.policy, "ecs:ListTasks") && strcontains(aws_iam_role_policy.person.policy, "ecs:DescribeTaskDefinition")
    error_message = "Whoever has to stop a task has to see which there are, and which image would run."
  }
  assert {
    condition     = strcontains(aws_iam_role.person.assume_role_policy, "aws:MultiFactorAuthPresent") && strcontains(aws_iam_role.person.assume_role_policy, "aws:MultiFactorAuthAge") && aws_iam_role.person.max_session_duration == 3600
    error_message = "The person's role needs a second factor within the hour, and lasts an hour."
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.person.policy, "cloudshell:CreateSession") && !strcontains(aws_iam_role_policy.person.policy, "cloudshell:*") && !strcontains(aws_iam_role_policy.person.policy, "FileUploadUrls")
    error_message = "A person gets the browser's command window, by name and without its transfers."
  }
  assert {
    condition     = !strcontains(aws_iam_role.person.assume_role_policy, "aws:RequestedRegion")
    error_message = "A person may come from AWS's website, whose address is another Region's. A machine takes it in its own (below)."
  }
}

run "a_task_reaches_only_its_record_and_the_approval" {
  command = apply
  assert {
    condition     = !strcontains(aws_iam_role_policy.task["database"].policy, "lambda:InvokeFunction") && strcontains(aws_iam_role_policy.task["keys"].policy, "lambda:InvokeFunction")
    error_message = "Only the key runner asks for the recovery key."
  }
  assert {
    condition     = alltrue([for p in aws_iam_role_policy.task : !strcontains(p.policy, "s3:DeleteObject") && !strcontains(p.policy, "kms:")])
    error_message = "No task may delete from the record or use a key of its own."
  }
}

run "no_weekly_test_rights_unless_asked" {
  command = apply
  assert {
    condition     = !strcontains(aws_iam_role_policy.person.policy, "family-weekly-restore")
    error_message = "Only the backup account's person role starts the weekly test."
  }
}

run "an_image_by_tag_is_refused" {
  command = plan
  variables {
    images = { keys = "r.example/keys:latest", database = "r.example/db:latest" }
  }
  expect_failures = [var.images]
}

run "outside_staging_a_role_may_not_take_the_persons" {
  command = plan
  variables {
    name              = "family-prod"
    person_principals = ["arn:aws:iam::222222222222:role/example-role"]
  }
  expect_failures = [var.person_principals]
}

run "but_for_the_test_phase_and_never_beside_a_person" {
  command = plan
  variables {
    name              = "family-prod"
    machine_starts    = true
    person_principals = ["arn:aws:iam::222222222222:role/example-role"]
  }
  assert {
    condition     = strcontains(aws_iam_role.person.assume_role_policy, "example-role") && !strcontains(aws_iam_role.person.assume_role_policy, "MultiFactorAuthPresent")
    error_message = "The administration machine's role takes it then."
  }
}

run "in_the_test_phase_neither_both" {
  command = plan
  variables {
    name              = "family-prod"
    machine_starts    = true
    person_principals = ["arn:aws:iam::222222222222:user/example-person", "arn:aws:iam::222222222222:role/example-role"]
  }
  expect_failures = [var.person_principals]
}

run "never_a_person_and_a_machine_both" {
  command = plan
  variables {
    person_principals = ["arn:aws:iam::222222222222:user/example-person", "arn:aws:iam::222222222222:role/example-role"]
  }
  expect_failures = [var.person_principals]
}

run "in_staging_the_administration_role_may_until_the_owner_has_a_sign_in" {
  command = apply
  variables {
    person_principals = ["arn:aws:iam::222222222222:role/example-role"]
  }
  assert {
    condition     = !strcontains(aws_iam_role_policy.person.policy, "cloudshell") && !strcontains(aws_iam_role.person.assume_role_policy, "MultiFactorAuthPresent") && strcontains(aws_iam_role.person.assume_role_policy, "aws:RequestedRegion")
    error_message = "A machine's role shows no second factor, and takes the role in its Region only."
  }
}

run "before_an_image_is_built_there_is_a_place_to_push_it_and_nothing_to_run" {
  command = apply
  variables {
    images = {}
  }
  assert {
    condition     = length(aws_ecs_task_definition.restore) == 0 && length(aws_ecr_repository.restore) == 2
    error_message = "The repositories stand first."
  }
  assert {
    condition     = alltrue([for r in aws_ecr_repository.restore : r.image_tag_mutability == "IMMUTABLE"])
    error_message = "A tag can't be moved."
  }
}

run "the_database_restore_reads_the_ledger_and_changes_nothing" {
  command = apply
  variables {
    erasure_table = "example-erasure"
    weekly_test   = true
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.task["database"].policy, "dynamodb:GetItem") && !strcontains(aws_iam_role_policy.task["keys"].policy, "dynamodb:")
    error_message = "Only the database's restore reads the erasure ledger."
  }
  assert {
    condition     = alltrue([for verb in ["PutItem", "UpdateItem", "DeleteItem"] : !strcontains(aws_iam_role_policy.task["database"].policy, verb)])
    error_message = "The erasure ledger is only read."
  }
  assert {
    condition     = strcontains(aws_iam_role_policy.person.policy, "family-weekly-restore")
    error_message = "The backup account's person role starts the weekly test."
  }
}

run "nothing_charged_by_the_hour_until_a_run" {
  command = apply
  assert {
    condition     = length(aws_vpc_endpoint.private) == 0 && aws_vpc_endpoint.s3.vpc_endpoint_type == "Gateway"
    error_message = "Only the free endpoint stands by itself."
  }
}

run "before_a_run_keys_the_log_sts_and_the_hand_out_are_reached_inside" {
  command = apply
  variables {
    endpoints_until = timeadd(timestamp(), "6h")
  }
  assert {
    condition     = toset(keys(aws_vpc_endpoint.private)) == toset(["kms", "logs", "sts", "lambda"])
    error_message = "The session works from this network alone."
  }
  assert {
    condition = (
      aws_scheduler_schedule.endpoints_end["end"].schedule_expression == "at(${trimsuffix(var.endpoints_until, "Z")})" &&
      aws_scheduler_schedule.endpoints_end["again-kms"].schedule_expression == "at(${trimsuffix(timeadd(var.endpoints_until, "30m"), "Z")})" &&
      alltrue([for name, e in aws_vpc_endpoint.private : jsondecode(aws_scheduler_schedule.endpoints_end["again-${name}"].target[0].input).VpcEndpointIds == [e.id]]) &&
      aws_scheduler_schedule.endpoints_end["end"].target[0].arn == "arn:aws:scheduler:::aws-sdk:ec2:deleteVpcEndpoints" &&
      toset(jsondecode(aws_scheduler_schedule.endpoints_end["end"].target[0].input).VpcEndpointIds) == toset([for e in aws_vpc_endpoint.private : e.id]) &&
      jsondecode(aws_iam_role_policy.endpoints_end[0].policy).Statement[0].Action == "ec2:DeleteVpcEndpoints" && length(jsondecode(aws_iam_role_policy.endpoints_end[0].policy).Statement[0].Resource) == 4
    )
    error_message = "AWS deletes each of them at that time, and may delete nothing else."
  }
}

run "the_endpoints_stand_for_a_day_at_most" {
  command = plan
  variables {
    endpoints_until = timeadd(timestamp(), "25h")
  }
  expect_failures = [var.endpoints_until]
}

run "a_time_that_passed_or_is_too_near_makes_none" {
  command = apply
  variables {
    endpoints_until = timeadd(timestamp(), "10m")
  }
  assert {
    condition     = length(aws_vpc_endpoint.private) == 0 && length(aws_scheduler_schedule.endpoints_end) == 0
    error_message = "What would stand without its end isn't made."
  }
}

run "a_rehearsal_has_a_task_of_its_own" {
  command = apply
  variables {
    images          = { keys = "r.example/keys@sha256:0000000000000000000000000000000000000000000000000000000000000000", rehearsal = "r.example/own@sha256:2222222222222222222222222222222222222222222222222222222222222222" }
    rehearsal       = { records_bucket = "family-stage-rehearsal-records-111111111111" }
    endpoints_until = timeadd(timestamp(), "6h")
  }
  assert {
    condition = (
      aws_ecs_task_definition.restore["rehearsal"].family == "family-stage-restore-rehearsal" &&
      jsondecode(aws_ecs_task_definition.restore["rehearsal"].container_definitions)[0].environment == [{ name = "RESTORE_ENVIRONMENT", value = "rehearsal" }] &&
      jsondecode(aws_ecs_task_definition.restore["keys"].container_definitions)[0].environment == [{ name = "RESTORE_ENVIRONMENT", value = "staging" }]
    )
    error_message = "Its program is told that it is a rehearsal, and the real one that it isn't."
  }
  assert {
    condition = (
      strcontains(aws_iam_role_policy.task["rehearsal"].policy, "family-stage-rehearsal-records-111111111111") && !strcontains(aws_iam_role_policy.task["rehearsal"].policy, "example-restore-records") &&
      !strcontains(aws_iam_role_policy.task["keys"].policy, "rehearsal")
    )
    error_message = "Neither task reaches the other's records."
  }
  assert {
    condition     = length(jsondecode(aws_scheduler_schedule.endpoints_end["end"].target[0].input).VpcEndpointIds) == 5 && aws_vpc_endpoint.second_table[0].service_region == "us-west-2" && aws_vpc_endpoint.tables[0].vpc_endpoint_type == "Gateway"
    error_message = "The way to the second table ends with the others."
  }
  assert {
    condition     = output.rehearsal_runner.role == "family-stage-restore-rehearsal" && aws_ecr_repository.restore["rehearsal"].force_delete && !aws_ecr_repository.restore["keys"].force_delete
    error_message = "The recovery key's function gets its name, and its images go with it."
  }
}

run "a_machine_starts_the_rehearsals_task_alone_and_for_days" {
  command = apply
  variables {
    images    = { keys = "r.example/keys@sha256:0000000000000000000000000000000000000000000000000000000000000000", rehearsal = "r.example/own@sha256:2222222222222222222222222222222222222222222222222222222222222222" }
    rehearsal = { records_bucket = "family-stage-rehearsal-records-111111111111" }
    starter   = { principal = "arn:aws:iam::222222222222:role/example-role", from = "2099-01-20T12:00:00Z", until = "2099-01-23T00:00:00Z" }
  }
  assert {
    condition = jsonencode([for s in jsondecode(aws_iam_role_policy.starter[0].policy).Statement : [s.Effect, s.Action, s.Resource] if s.Action != "ecs:DescribeTasks"]) == jsonencode([
      ["Allow", "ecs:RunTask", [for end in ["", ":*"] : "arn:aws:ecs:us-west-1:111111111111:task-definition/family-stage-restore-rehearsal${end}"]],
      ["Allow", "ecs:ExecuteCommand", [aws_ecs_cluster.restores.arn, "arn:aws:ecs:us-west-1:111111111111:task/family-stage-restores/*"]],
      ["Allow", "iam:PassRole", ["arn:aws:iam::111111111111:role/family-stage-restore-rehearsal", aws_iam_role.execution.arn]],
      ["Deny", "*", "*"],
    ])
    error_message = "That one task, its container and its two roles, and nothing afterwards."
  }
  assert {
    condition = (
      jsondecode(aws_iam_role.starter[0].assume_role_policy).Statement[0].Condition.DateLessThan["aws:CurrentTime"] == "2099-01-23T00:00:00Z" &&
      jsondecode(aws_ecs_task_definition.restore["rehearsal"].container_definitions)[0].name == "rehearsal" && jsondecode(aws_ecs_task_definition.restore["keys"].container_definitions)[0].name == "restore" &&
      output.rehearsal_runner.containers == ["rehearsal"] && jsonencode(output.rule_inputs.starter) == jsonencode({ container = "rehearsal", role = "family-stage-restore-starter", task = "family-stage-restore-rehearsal" })
    )
    error_message = "It ends by itself, and the rehearsal's container is the only one of that name."
  }
  assert {
    condition     = contains(jsondecode(aws_cloudwatch_event_rule.told["taken"].event_pattern).detail.requestParameters.roleArn, "arn:aws:iam::111111111111:role/family-stage-restore-starter")
    error_message = "The owner is told when it's taken, as with their own."
  }
  assert {
    condition     = strcontains(aws_iam_role.person.assume_role_policy, "aws:MultiFactorAuthPresent") && !strcontains(aws_iam_role.person.assume_role_policy, "example-role")
    error_message = "The person's own role stays the person's."
  }
}

run "the_machines_role_is_gone_once_its_time_has_passed" {
  command = apply
  variables {
    rehearsal = { records_bucket = "family-stage-rehearsal-records-111111111111" }
    starter   = { principal = "arn:aws:iam::222222222222:role/example-role", from = "2020-01-20T12:00:00Z", until = "2020-01-23T00:00:00Z" }
  }
  assert {
    condition     = length(aws_iam_role.starter) == 0 && output.rule_inputs.starter == null
    error_message = "The next plan takes it away."
  }
}

run "no_machine_without_a_rehearsal" {
  command = plan
  variables {
    starter = { principal = "arn:aws:iam::222222222222:role/example-role", from = "2099-01-20T12:00:00Z", until = "2099-01-23T00:00:00Z" }
  }
  expect_failures = [var.starter]
}

run "nor_for_longer_than_five_days" {
  command = plan
  variables {
    rehearsal = { records_bucket = "family-stage-rehearsal-records-111111111111" }
    starter   = { principal = "arn:aws:iam::222222222222:role/example-role", from = "2099-01-01T12:00:00Z", until = "2099-01-23T00:00:00Z" }
  }
  expect_failures = [var.starter]
}

run "no_rehearsal_in_another_account" {
  command = plan
  variables {
    name      = "family-prod"
    rehearsal = { records_bucket = "family-prod-rehearsal-records-111111111111" }
  }
  expect_failures = [var.rehearsal]
}

run "no_task_keeps_a_right_of_the_system" {
  command = apply
  assert {
    condition     = alltrue([for d in aws_ecs_task_definition.restore : jsondecode(d.container_definitions)[0].linuxParameters == { initProcessEnabled = true, capabilities = { drop = ["ALL"] } }])
    error_message = "The program needs none."
  }
}

run "the_approving_function_is_not_the_tasks" {
  command = plan
  variables {
    handout_function_arn = "arn:aws:lambda:us-west-1:111111111111:function:example-recovery-approver"
  }
  expect_failures = [var.handout_function_arn]
}

run "only_the_four_rules_publish_to_the_owner" {
  command = apply
  assert {
    condition = [for s in jsondecode(aws_sns_topic_policy.uses.policy).Statement : [s.Principal, s.Action, s.Resource, s.Condition] if s.Effect == "Allow"] == [
      [{ Service = "events.amazonaws.com" }, "sns:Publish", aws_sns_topic.uses.arn, { ArnEquals = { "aws:SourceArn" = [for r in aws_cloudwatch_event_rule.told : r.arn] } }]
    ] && length(aws_cloudwatch_event_rule.told) == 4
    error_message = "A rule of anybody's own must not reach the owner."
  }
  assert {
    condition = jsonencode([for s in jsondecode(aws_sns_topic_policy.uses.policy).Statement : [s.Principal, s.Action, s.Resource, s.Condition] if s.Effect == "Deny"]) == jsonencode([
      ["*", "sns:Publish", aws_sns_topic.uses.arn, {
        ArnNotEquals = { "aws:PrincipalArn" = ["arn:aws:iam::111111111111:role/family-stage-recovery-approver", "arn:aws:iam::111111111111:role/family-stage-recovery-handout"] }
        BoolIfExists = { "aws:PrincipalIsAWSService" = "false" }
      }]
    ])
    error_message = "Nobody else writes to the owner, whatever their own policy says: only the recovery key's two functions."
  }
  assert {
    condition = { for name, r in aws_cloudwatch_event_rule.told : name => [jsondecode(r.event_pattern).source, jsondecode(r.event_pattern).account, r.state] } == {
      for name, source in { attached = "aws.ecs", registered = "aws.ecs", started = "aws.ecs", taken = "aws.sts" } : name => [[source], ["111111111111"], "ENABLED_WITH_ALL_CLOUDTRAIL_MANAGEMENT_EVENTS"]
    }
    error_message = "Only what AWS itself recorded in this account is told."
  }
  assert {
    condition     = output.rule_inputs.alarm.publishers == ["family-stage-recovery-approver", "family-stage-recovery-handout"]
    error_message = "The organization rule is given the same two."
  }
  assert {
    condition     = output.rule_inputs.alarm.policy == aws_sns_topic_policy.uses.policy && output.rule_inputs.alarm.subscriptions == 1
    error_message = "What is compared is what is applied."
  }
}

run "a_record_is_not_taken_away_and_the_pull_is_of_the_two_images_alone" {
  command = apply
  assert {
    condition     = alltrue([for verb in ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:PutLifecycleConfiguration"] : strcontains(aws_s3_bucket_policy.records.policy, verb)])
    error_message = "A line of the record is neither deleted nor expired."
  }
  assert {
    condition     = !strcontains(aws_iam_role_policy.execution.policy, "repository/*") && strcontains(aws_iam_role.execution.assume_role_policy, "aws:SourceAccount")
    error_message = "The pull is of the restore's own images, for this account's tasks."
  }
}

run "the_program_before_stays_startable_until_it_is_withdrawn" {
  command = apply
  assert {
    condition     = aws_ecs_task_definition.restore["keys"].skip_destroy && !aws_ecs_task_definition.restore["database"].skip_destroy
    error_message = "With a new image there must be no hour without a program that the owner accepted."
  }
  assert {
    condition     = aws_ecr_repository.restore["keys"].image_tag_mutability == "IMMUTABLE" && !aws_ecr_repository.restore["keys"].force_delete
    error_message = "Its image stays as well."
  }
}

run "a_record_is_locked_for_a_year_and_gone_35_days_later" {
  command = apply
  assert {
    condition = (
      aws_s3_bucket_object_lock_configuration.records.rule[0].default_retention[0].days == 365 && aws_s3_bucket_object_lock_configuration.records.rule[0].default_retention[0].mode == "COMPLIANCE" &&
      aws_s3_bucket_lifecycle_configuration.records.rule[0].expiration[0].days == 400 && aws_s3_bucket_lifecycle_configuration.records.rule[0].noncurrent_version_expiration[0].noncurrent_days == 1 &&
      aws_s3_bucket_lifecycle_configuration.records.rule[1].expiration[0].expired_object_delete_marker && alltrue([for r in aws_s3_bucket_lifecycle_configuration.records.rule : r.status == "Enabled"])
    )
    error_message = "Never deleted before the lock ends, and nothing stays for good."
  }
  assert {
    condition     = output.rule_inputs.buckets == ["example-restore-records", "family-stage-restore-evidence-111111111111"]
    error_message = "The organization's rule keeps both buckets' own rules."
  }
}

run "the_evidence_is_gone_after_14_days_and_each_writes_only_its_own_part" {
  command = apply
  assert {
    condition     = aws_s3_bucket_lifecycle_configuration.evidence.rule[0].status == "Enabled" && aws_s3_bucket_lifecycle_configuration.evidence.rule[0].expiration[0].days == 14 && aws_s3_bucket.evidence.bucket == "family-stage-restore-evidence-111111111111"
    error_message = "Every file goes, in a bucket of its own."
  }
  assert {
    condition = { for role, policy in merge({ person = aws_iam_role_policy.person.policy }, { for kind, p in aws_iam_role_policy.task : kind => p.policy }) :
      role => flatten([for s in jsondecode(policy).Statement : [for r in flatten([s.Resource]) : "${join(",", flatten([s.Action]))} ${replace(r, "arn:aws:s3:::family-stage-restore-evidence-111111111111", "")}" if strcontains(r, "restore-evidence-1")]])
      } == {
      person   = ["s3:PutObject /restore-evidence/*/stated.json", "s3:PutObject /restore-evidence/*/stated-?.json", "s3:GetObject /for-the-owner/*", "s3:ListBucket "]
      keys     = ["s3:GetObject /restore-evidence/*", "s3:PutObject /restore-evidence/*/for-gathering.json", "s3:PutObject /restore-evidence/*/evidence.json", "s3:PutObject /restore-evidence/*/for-gathering-?.json", "s3:PutObject /restore-evidence/*/evidence-?.json", "s3:ListBucket "]
      database = []
    }
    error_message = "The person states, and reads only what is for them. The task gathers. The database's restore has none of it."
  }
  assert {
    condition = jsonencode([for s in jsondecode(aws_s3_bucket_policy.evidence.policy).Statement : [s.Effect, s.Principal, s.Action, try(s.Condition, null)] if s.Sid != "OnlyOverTls"]) == jsonencode([
      ["Deny", "*", "s3:PutObject", { Null = { "s3:if-none-match" = "true" } }],
      ["Deny", "*", "s3:PutObject", { ArnNotEquals = { "aws:PrincipalArn" = ["arn:aws:iam::111111111111:role/family-stage-restore-keys", "arn:aws:iam::111111111111:role/family-stage-restore-person", "arn:aws:iam::333333333333:role/family-stage-restore-hand-over", "arn:aws:iam::333333333333:role/family-stage-restore-list", "arn:aws:iam::333333333333:role/family-stage-restore-removed", "arn:aws:iam::333333333333:role/family-stage-restore-replay", "arn:aws:iam::333333333333:role/family-stage-restore-to-tell"] } }],
      ["Deny", "*", ["s3:DeleteObject", "s3:DeleteObjectVersion"], null],
      ["Deny", "*", ["s3:GetObject", "s3:GetObjectVersion"], { ArnNotEquals = { "aws:PrincipalArn" = "arn:aws:iam::111111111111:role/family-stage-restore-keys" } }],
      ["Deny", "*", ["s3:GetObject", "s3:GetObjectVersion"], { ArnNotEquals = { "aws:PrincipalArn" = "arn:aws:iam::111111111111:role/family-stage-restore-person" } }],
      ["Allow", { AWS = "arn:aws:iam::333333333333:root" }, "s3:PutObject", { ArnEquals = { "aws:PrincipalArn" = ["arn:aws:iam::333333333333:role/family-stage-restore-hand-over", "arn:aws:iam::333333333333:role/family-stage-restore-list", "arn:aws:iam::333333333333:role/family-stage-restore-removed", "arn:aws:iam::333333333333:role/family-stage-restore-replay", "arn:aws:iam::333333333333:role/family-stage-restore-to-tell"] } }],
      ["Deny", "*", "s3:PutObject", { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::111111111111:role/family-stage-restore-keys" } }],
      ["Deny", "*", "s3:PutObject", { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::111111111111:role/family-stage-restore-person" } }],
      ["Deny", "*", "s3:PutObject", { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::333333333333:role/family-stage-restore-hand-over" } }],
      ["Deny", "*", "s3:PutObject", { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::333333333333:role/family-stage-restore-list" } }],
      ["Deny", "*", "s3:PutObject", { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::333333333333:role/family-stage-restore-removed" } }],
      ["Deny", "*", "s3:PutObject", { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::333333333333:role/family-stage-restore-replay" } }],
      ["Deny", "*", "s3:PutObject", { ArnEquals = { "aws:PrincipalArn" = "arn:aws:iam::333333333333:role/family-stage-restore-to-tell" } }],
    ])
    error_message = "Written once, by seven roles alone, each part read by one, and deleted by nobody."
  }
  assert {
    condition = { for s in jsondecode(aws_s3_bucket_policy.evidence.policy).Statement : reverse(split("/", s.Condition.ArnEquals["aws:PrincipalArn"]))[0] => [for r in s.NotResource : trimprefix(r, "arn:aws:s3:::family-stage-restore-evidence-111111111111/")] if can(s.NotResource) && s.Action == "s3:PutObject" } == {
      family-stage-restore-keys      = ["restore-evidence/*/for-gathering.json", "restore-evidence/*/evidence.json", "restore-evidence/*/for-gathering-?.json", "restore-evidence/*/evidence-?.json"]
      family-stage-restore-person    = ["restore-evidence/*/stated.json", "restore-evidence/*/stated-?.json"]
      family-stage-restore-list      = ["restore-evidence/*/family-list.json", "restore-evidence/*/family-list-?.json"]
      family-stage-restore-removed   = ["restore-evidence/*/family-removed.json", "restore-evidence/*/family-removed-?.json"]
      family-stage-restore-to-tell   = ["for-the-owner/*/to-tell.txt", "for-the-owner/*/to-tell-?.txt"]
      family-stage-restore-replay    = ["for-the-owner/*/replay.txt", "for-the-owner/*/replay-?.txt"]
      family-stage-restore-hand-over = ["for-the-owner/*/hand-over.txt", "for-the-owner/*/hand-over-?.txt"]
    }
    error_message = "Each writes its own files alone, whatever its own policy says."
  }
}

run "each_right_is_as_narrow_as_aws_has_it" {
  command = apply
  variables {
    weekly_test = true
  }
  assert {
    condition = alltrue(flatten([for p in concat([aws_iam_role_policy.person, aws_iam_role_policy.execution], values(aws_iam_role_policy.task)) : [
      for s in jsondecode(p.policy).Statement : try(s.Condition.StringEquals["aws:RequestedRegion"], "") == "us-west-1" if s.Resource == "*"
    ]])) && length(flatten([for p in concat([aws_iam_role_policy.execution], values(aws_iam_role_policy.task)) : [for s in jsondecode(p.policy).Statement : s.Sid == null if s.Resource == "*" && can(s.Sid)]])) == 2
    error_message = "What can't be limited to a resource is limited to the one Region."
  }
  assert {
    condition = jsonencode(sort([for s in jsondecode(aws_iam_role_policy.person.policy).Statement : s.Resource if s.Action == "iam:PassRole"])) == jsonencode(sort([
      aws_iam_role.execution.arn, "arn:aws:iam::111111111111:role/family-stage-restore-database", "arn:aws:iam::111111111111:role/family-stage-restore-keys",
      "arn:aws:iam::111111111111:role/family-weekly-restore", "arn:aws:iam::111111111111:role/family-weekly-restore-execution",
      ])) && alltrue([for s in jsondecode(aws_iam_role_policy.person.policy).Statement :
      s.Condition.StringEquals["iam:PassedToService"] == "ecs-tasks.amazonaws.com" if s.Action == "iam:PassRole"
    ])
    error_message = "One role a statement, each to a task alone."
  }
}

run "the_check_is_told_each_role_as_it_is" {
  command = plan
  assert {
    condition     = jsonencode({ for name, one in output.roles : name => [one.name, one.seconds] }) == jsonencode({ family-stage-restore-keys = ["restore", 3600], family-stage-restore-database = ["restore", 3600], family-stage-restore-execution = ["pull", 3600], family-stage-restore-person = ["start-and-attach", 3600] })
    error_message = "the four roles, each with its one policy's name and how long its sessions are"
  }
  assert {
    condition     = output.roles["family-stage-restore-keys"].trust == aws_iam_role.task["keys"].assume_role_policy && output.roles["family-stage-restore-database"].policy == aws_iam_role_policy.task["database"].policy && output.roles["family-stage-restore-person"].policy == aws_iam_role_policy.person.policy
    error_message = "what is compared is what Terraform writes"
  }
}
