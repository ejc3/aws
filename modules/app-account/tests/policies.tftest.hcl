mock_provider "aws" {}
mock_provider "aws" { alias = "app" }
mock_provider "cloudflare" {}

variables {
  app                     = "example-app"
  ou_name                 = "Example App"
  email                   = "example-root@example.com"
  organization_root_id    = "r-example"
  region                  = "us-west-1"
  global_actions          = ["iam:*", "sts:*"]
  bootstrap_audit_key_arn = "arn:aws:kms:us-west-1:111122223333:key/12345678-1234-1234-1234-123456789012"
  appliers = {
    pinned_role_arn      = "arn:aws:iam::111122223333:role/example-admin"
    applier_instance_arn = "arn:aws:ec2:us-west-1:111122223333:instance/i-0123456789abcdef0"
  }
}

run "a_persons_own_user_is_the_one_exception_and_gets_no_access_key" {
  command = plan
  variables {
    appliers     = merge(var.appliers, { nextjs_dev_role_arn = "arn:aws:iam::111122223333:role/example-staging-dev" })
    person_users = ["example-owner"]
  }
  assert {
    condition = [for s in jsondecode(aws_organizations_policy.guardrails.content).Statement : [s.Sid, s.Action, try(s.NotResource, s.Resource)] if contains(["DenyAccessKeys", "DenyIamUsersButThese", "DenyIamUsersAndKeys"], s.Sid)] == [
      ["DenyAccessKeys", "iam:CreateAccessKey", "*"],
      ["DenyIamUsersButThese", ["iam:CreateUser", "iam:CreateLoginProfile", "iam:UpdateLoginProfile"], ["arn:aws:iam::*:user/example-owner"]],
    ]
    error_message = "By its full name, and never with an access key."
  }
}

run "the_existing_single_region_policy_is_exact" {
  command = plan

  variables {
    appliers                = merge(var.appliers, { nextjs_dev_role_arn = "arn:aws:iam::111122223333:role/example-staging-dev" })
    bootstrap_audit_key_arn = null
    monthly_budget_usd      = 60
    budget_email            = "example-alert@example.com"
  }

  assert {
    condition = aws_organizations_policy.guardrails.content == jsonencode({
      Version = "2012-10-17"
      Statement = [
        {
          Sid       = "DenyOutsideTheAppsRegion"
          Effect    = "Deny"
          NotAction = ["iam:*", "sts:*"]
          Resource  = "*"
          Condition = { StringNotEquals = { "aws:RequestedRegion" = ["us-west-1"] } }
        },
        {
          Sid      = "DenyLeavingTheOrganization"
          Effect   = "Deny"
          Action   = "organizations:LeaveOrganization"
          Resource = "*"
        },
        {
          Sid      = "DenyIamUsersAndKeys"
          Effect   = "Deny"
          Action   = ["iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile", "iam:UpdateLoginProfile"]
          Resource = "*"
        },
        {
          Sid      = "DenyBucketsOutsideTheAppsRegion"
          Effect   = "Deny"
          Action   = "s3:CreateBucket"
          Resource = "*"
          Condition = {
            StringNotEquals = { "s3:LocationConstraint" = ["us-west-1"] }
            Null            = { "s3:LocationConstraint" = "false" }
          }
        },
      ]
    })
    error_message = "The single-region SCP must render exactly as before."
  }

  assert {
    condition = aws_iam_role.terraform.assume_role_policy == jsonencode({
      Version = "2012-10-17"
      Statement = [
        {
          Sid       = "FcvmArmOnly"
          Effect    = "Allow"
          Principal = { AWS = "arn:aws:iam::111122223333:role/example-admin" }
          Action    = "sts:AssumeRole"
          Condition = { StringEquals = { "ec2:SourceInstanceARN" = "arn:aws:ec2:us-west-1:111122223333:instance/i-0123456789abcdef0" } }
        },
        {
          Sid       = "OwnersNextjsContainer"
          Effect    = "Allow"
          Principal = { AWS = "arn:aws:iam::111122223333:role/example-staging-dev" }
          Action    = "sts:AssumeRole"
        },
      ]
    })
    error_message = "The staging apply trust must render exactly as before."
  }

  assert {
    condition = (
      length(aws_iam_role.organization_access) == 0 &&
      length(aws_organizations_policy.recovery) == 0 &&
      length(aws_organizations_policy_attachment.recovery) == 0 &&
      length(aws_organizations_policy.recovery_ledger) == 0 &&
      length(aws_organizations_policy_attachment.recovery_ledger) == 0 &&
      aws_organizations_account.this.role_name == "OrganizationAccountAccessRole" &&
      aws_budgets_budget.monthly[0].limit_amount == "60"
    )
    error_message = "Staging keeps its existing bootstrap and budget."
  }
}

run "recovery_adds_a_narrow_regional_ceiling_and_pins_both_roles" {
  command = plan

  variables {
    appliers = merge(var.appliers, { restrict_bootstrap = true, bootstrap_role_name = "ExampleBootstrap" })
    recovery = {
      peer_vpc_arn = "arn:aws:ec2:us-west-1:111122223333:vpc/vpc-0123456789abcdef0"
      region       = "us-west-2"
      actions      = ["rds:RestoreDBInstanceToPointInTime", "kms:CreateKey"]
    }
  }

  assert {
    condition     = aws_iam_role.organization_access[0].assume_role_policy == aws_iam_role.terraform.assume_role_policy
    error_message = "Bootstrap and workload apply must enforce the same trust."
  }

  assert {
    condition     = aws_organizations_account.this.role_name == "ExampleBootstrap" && aws_iam_role.organization_access[0].name == "ExampleBootstrap"
    error_message = "The imported role must be the role Organizations creates."
  }

  assert {
    condition = aws_iam_role.terraform.assume_role_policy == jsonencode({
      Version = "2012-10-17"
      Statement = [{
        Sid       = "DesignatedAdministrationInstance"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::111122223333:role/example-admin" }
        Action    = "sts:AssumeRole"
        Condition = { StringEquals = { "ec2:SourceInstanceARN" = "arn:aws:ec2:us-west-1:111122223333:instance/i-0123456789abcdef0" } }
      }]
    })
    error_message = "Only the chosen role with the chosen instance's EC2 credentials may assume the apply role."
  }

  assert {
    condition = one([
      for statement in jsondecode(aws_organizations_policy.recovery[0].content).Statement : statement
      if statement.Sid == "DenyNonRecoveryActionsInRecoveryRegion"
      ]) == jsondecode(jsonencode({
        Sid       = "DenyNonRecoveryActionsInRecoveryRegion"
        Effect    = "Deny"
        NotAction = ["iam:*", "sts:*", "rds:RestoreDBInstanceToPointInTime", "kms:CreateKey"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = "us-west-2" } }
    }))
    error_message = "The recovery region must admit only global and declared recovery actions."
  }

  assert {
    condition = tolist(one([
      for statement in jsondecode(aws_organizations_policy.guardrails.content).Statement :
      statement.Condition.StringNotEquals["s3:LocationConstraint"]
      if statement.Sid == "DenyBucketsOutsideTheAppsRegion"
    ])) == tolist(["us-west-1"])
    error_message = "The production recovery path does not open bucket creation in the recovery region."
  }

  assert {
    condition = one([
      for statement in jsondecode(aws_organizations_policy.recovery[0].content).Statement :
      statement.Condition.StringNotEquals["kms:MultiRegionKeyType"]
      if statement.Sid == "DenyNonReplicaKeysInRecoveryRegion"
    ]) == "REPLICA"
    error_message = "Only replica keys can be created in the recovery region."
  }
}

run "the_nightly_copys_parts_are_nobodys_business_but_the_apply_roles" {
  command = plan
  variables {
    recovery = {
      peer_vpc_arn = "arn:aws:ec2:us-west-1:111122223333:vpc/vpc-0123456789abcdef0"
      region       = "us-west-2"
      actions      = ["kms:DescribeKey"]
    }
  }
  assert {
    # What dolphin-labs' stack makes for it in the app's own Region (apps/family/infra/modules/app/dump.tf). The apply role is an administrator.
    # A rule with NotAction is about other Regions, or about one table.
    condition = alltrue(flatten([
      for policy in [aws_organizations_policy.guardrails.content, aws_organizations_policy.recovery[0].content] : [
        for s in jsondecode(policy).Statement : [
          for call in ["scheduler:CreateSchedule", "scheduler:CreateScheduleGroup", "scheduler:UpdateSchedule", "iam:PassRole", "iam:CreateRole", "ecr:CreateRepository",
            "ecs:RegisterTaskDefinition", "ecs:RunTask"] : !anytrue([
              for denied in flatten([try(s.Action, [])]) : can(regex("^${replace(denied, "*", ".*")}$", call))
          ])
        ]
      ]
    ]))
    error_message = "A rule on the account refuses something that the nightly copy's schedule is made of."
  }
}

run "a_restricted_account_cannot_admit_a_second_development_principal" {
  command = plan

  variables {
    appliers = merge(var.appliers, {
      restrict_bootstrap  = true
      nextjs_dev_role_arn = "arn:aws:iam::111122223333:role/example-staging-dev"
    })
  }

  expect_failures = [var.appliers]
}

run "a_restricted_bootstrap_depends_on_the_external_audit_key" {
  command = plan

  variables {
    appliers                = merge(var.appliers, { restrict_bootstrap = true })
    bootstrap_audit_key_arn = null
  }

  expect_failures = [aws_iam_role.organization_access]
}

run "the_dump_account_can_create_the_destination_bucket_without_a_budget" {
  command = plan

  variables {
    appliers = merge(var.appliers, { restrict_bootstrap = true })
    recovery = {
      peer_vpc_arn  = "arn:aws:ec2:us-west-1:111122223333:vpc/vpc-0123456789abcdef0"
      region        = "us-west-2"
      actions       = ["s3:CreateBucket", "s3:ReplicateObject", "kms:CreateKey", "rds:CreateDBInstance"]
      allow_buckets = true
    }
  }

  assert {
    condition = one([
      for statement in jsondecode(aws_organizations_policy.recovery[0].content).Statement :
      statement.Condition.ArnNotEquals["ec2:RequesterVpc"]
      if statement.Sid == "DenyPeeringFromOtherNetworks"
    ]) == var.recovery.peer_vpc_arn
    error_message = "Only the configured management VPC can initiate peering with the scratch VPC."
  }

  assert {
    condition = tolist(one([
      for statement in jsondecode(aws_organizations_policy.guardrails.content).Statement :
      statement.Condition.StringNotEquals["s3:LocationConstraint"]
      if statement.Sid == "DenyBucketsOutsideTheAppsRegion"
    ])) == tolist(["us-west-1", "us-west-2"])
    error_message = "The backup account can create buckets in both declared regions."
  }

  assert {
    condition     = length(aws_budgets_budget.monthly) == 0
    error_message = "No budget is created when the caller supplies none."
  }

  assert {
    condition = one([
      for statement in jsondecode(aws_organizations_policy.recovery[0].content).Statement :
      statement.Condition.BoolIfExists["rds:StorageEncrypted"]
      if statement.Sid == "DenyUnencryptedRecoveryDatabaseCreation"
    ]) == "false"
    error_message = "A new recovery database for the dump drill must be encrypted."
  }

  assert {
    condition = one([
      for statement in jsondecode(aws_organizations_policy.recovery[0].content).Statement :
      statement.Condition.BoolIfExists["rds:PubliclyAccessible"]
      if statement.Sid == "DenyPublicRecoveryDatabases"
    ]) == "true"
    error_message = "Recovery database creation must refuse the public default if accessibility is omitted."
  }
}

run "a_break_glass_instance_joins_the_pinned_trust" {
  command = plan

  variables {
    appliers = merge(var.appliers, {
      restrict_bootstrap        = true
      break_glass_instance_arns = ["arn:aws:ec2:us-west-1:111122223333:instance/i-0fedcba9876543210"]
    })
  }

  assert {
    condition = aws_iam_role.terraform.assume_role_policy == jsonencode({
      Version = "2012-10-17"
      Statement = [{
        Sid       = "DesignatedAdministrationInstance"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::111122223333:role/example-admin" }
        Action    = "sts:AssumeRole"
        Condition = { StringEquals = { "ec2:SourceInstanceARN" = [
          "arn:aws:ec2:us-west-1:111122223333:instance/i-0123456789abcdef0",
          "arn:aws:ec2:us-west-1:111122223333:instance/i-0fedcba9876543210",
        ] } }
      }]
    })
    error_message = "The break-glass instance is admitted with the same role and no other principal."
  }

  assert {
    condition     = aws_iam_role.organization_access[0].assume_role_policy == aws_iam_role.terraform.assume_role_policy
    error_message = "Bootstrap and workload apply must enforce the same trust."
  }
}

run "a_break_glass_applier_must_be_an_exact_instance" {
  command = plan

  variables {
    appliers = merge(var.appliers, { restrict_bootstrap = true, break_glass_instance_arns = ["arn:aws:ec2:us-west-1:111122223333:instance/*"] })
  }

  expect_failures = [var.appliers]
}

run "one_named_backup_ledger_replica_can_be_created" {
  command = plan

  variables {
    appliers = merge(var.appliers, { restrict_bootstrap = true, bootstrap_role_name = "ExampleBootstrap" })
    recovery = {
      peer_vpc_arn           = "arn:aws:ec2:us-west-1:111122223333:vpc/vpc-0123456789abcdef0"
      region                 = "us-west-2"
      actions                = ["kms:CreateKey"]
      allow_buckets          = true
      dynamodb_replica_table = "family-backup-erasure"
    }
  }

  assert {
    condition = contains(one([
      for statement in jsondecode(aws_organizations_policy.recovery[0].content).Statement :
      statement.NotAction if statement.Sid == "DenyNonRecoveryActionsInRecoveryRegion"
    ]), "dynamodb:*")
    error_message = "The regional ceiling must admit the declared replica operation."
  }

  assert {
    condition = (
      !contains(one([
        for statement in jsondecode(aws_organizations_policy.recovery[0].content).Statement :
        statement.Action if statement.Sid == "DenyUnreviewedCrossRegionCopies"
      ]), "dynamodb:*") &&
      one([
        for statement in jsondecode(aws_organizations_policy.recovery_ledger[0].content).Statement :
        statement.NotResource if statement.Sid == "DenyOtherGlobalTableReplicas"
      ]) == "arn:aws:dynamodb:us-west-2:*:table/family-backup-erasure" &&
      one([
        for statement in jsondecode(aws_organizations_policy.recovery_ledger[0].content).Statement :
        statement.Condition.ArnNotLike["aws:PrincipalArn"] if statement.Sid == "DenyReplicaCreationByOtherRoles"
      ]) == "arn:aws:iam::*:role/ExampleBootstrap"
    )
    error_message = "The backup OU feature relaxes the denial only for its named recovery table and the bootstrap role."
  }
}

run "named_tables_are_all_a_second_region_admits" {
  command = plan

  variables {
    appliers                = merge(var.appliers, { nextjs_dev_role_arn = "arn:aws:iam::111122223333:role/example-staging-dev" })
    bootstrap_audit_key_arn = null
    monthly_budget_usd      = 60
    budget_email            = "example-alert@example.com"
    second_region_tables    = { region = "us-west-2", names = ["example-table"] }
  }

  assert {
    condition = [
      for s in jsondecode(aws_organizations_policy.guardrails.content).Statement : s
      if contains(["DenyOutsideTheAppsRegion", "DenyDynamoDbInAnyOtherRegion", "DenyOtherTablesInTheSecondRegion"], s.Sid)
      ] == jsondecode(jsonencode([
        {
          Sid       = "DenyOutsideTheAppsRegion"
          Effect    = "Deny"
          NotAction = ["iam:*", "sts:*", "dynamodb:*"]
          Resource  = "*"
          Condition = { StringNotEquals = { "aws:RequestedRegion" = ["us-west-1"] } }
        },
        {
          Sid       = "DenyDynamoDbInAnyOtherRegion"
          Effect    = "Deny"
          Action    = "dynamodb:*"
          Resource  = "*"
          Condition = { StringNotEquals = { "aws:RequestedRegion" = ["us-west-1", "us-west-2"] } }
        },
        {
          Sid         = "DenyOtherTablesInTheSecondRegion"
          Effect      = "Deny"
          Action      = "dynamodb:*"
          NotResource = ["arn:aws:dynamodb:us-west-2:*:table/example-table"]
          Condition   = { StringEquals = { "aws:RequestedRegion" = "us-west-2" } }
        },
    ]))
    error_message = "The second Region admits DynamoDB on the named table alone; every other Region and action stays refused."
  }
  assert {
    condition     = length(jsondecode(aws_organizations_policy.guardrails.content).Statement) == 6 && length(aws_organizations_policy.guardrails.content) <= 5120
    error_message = "The other guardrails stay as they were."
  }
}

run "a_second_region_names_its_tables_exactly" {
  command = plan
  variables {
    second_region_tables = { region = "us-west-2", names = ["example-*"] }
  }
  expect_failures = [var.second_region_tables]
}
