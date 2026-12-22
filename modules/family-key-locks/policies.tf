# Every policy here is built from the module's inputs alone, so scripts/test-family-key-locks.py renders this one block
# with Terraform's own console and checks who may do what, offline. Keep it that way: no resource or data source here.
locals {
  table_name = "${var.name}-key-locks"
  role_name  = "${var.name}-key-locks"
  role_arn   = "arn:aws:iam::${var.account_id}:role/${local.role_name}"
  table_arns = [for r in [var.regions.first, var.regions.second] : "arn:aws:dynamodb:${r}:${var.account_id}:table/${local.table_name}"]
  issuer     = split(":oidc-provider/", var.federation.oidc_provider_arn)[1]

  # What the service does (dolphin-labs services/identity/src/locks.ts): one item at a time, and it never deletes.
  # IAM cannot tell a wipe, which puts a marker, from a write of a lock: the service's own condition on every write of
  # a lock keeps it from writing over a marker.
  service_actions = ["dynamodb:GetItem", "dynamodb:PutItem"]

  # What would keep, copy or lose an item. DynamoDB takes streams, deletion protection and the table's replicas through
  # UpdateTable, so refusing that call refuses them all. An expiry (time to live) would remove a wiped lock's marker.
  history_actions = [
    "dynamodb:CreateBackup",
    "dynamodb:CreateGlobalTable",
    "dynamodb:CreateTableReplica",
    "dynamodb:DeleteTable",
    "dynamodb:EnableKinesisStreamingDestination",
    "dynamodb:ExportTableToPointInTime",
    "dynamodb:StartAwsBackupJob",
    "dynamodb:UpdateContinuousBackups",
    "dynamodb:UpdateGlobalTable",
    "dynamodb:UpdateKinesisStreamingDestination",
    "dynamodb:UpdateTable",
    "dynamodb:UpdateTimeToLive",
  ]
  # Reading or changing more than one item, or removing one. A restore knows the ids it needs.
  bulk_actions = [
    "dynamodb:BatchGetItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:DeleteItem",
    "dynamodb:PartiQLDelete",
    "dynamodb:PartiQLInsert",
    "dynamodb:PartiQLSelect",
    "dynamodb:PartiQLUpdate",
    "dynamodb:Query",
    "dynamodb:Scan",
    "dynamodb:UpdateItem",
  ]
  policy_actions = ["dynamodb:DeleteResourcePolicy", "dynamodb:PutResourcePolicy"]
  role_actions = [
    "iam:AttachRolePolicy",
    "iam:DeleteRolePermissionsBoundary",
    "iam:DeleteRolePolicy",
    "iam:DetachRolePolicy",
    "iam:PutRolePermissionsBoundary",
    "iam:PutRolePolicy",
    "iam:TagRole",
    "iam:UntagRole",
    "iam:UpdateAssumeRolePolicy",
    "iam:UpdateRole",
    "iam:UpdateRoleDescription",
  ]

  # As modules/family-key-broker's trust: the service's own federation token, for this audience and subject.
  trust_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "FederationIssuerOnly"
      Effect    = "Allow"
      Principal = { Federated = var.federation.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.issuer}:aud" = var.federation.audience
          "${local.issuer}:sub" = var.federation.subject
        }
        StringEqualsIfExists = { "${local.issuer}:oaud" = var.federation.audience }
      }
    }]
  })

  role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "OneLockAtATime"
        Effect   = "Allow"
        Action   = local.service_actions
        Resource = local.table_arns
      },
      {
        Sid       = "NothingElse"
        Effect    = "Deny"
        NotAction = local.service_actions
        Resource  = "*"
      },
      {
        Sid         = "NoOtherTable"
        Effect      = "Deny"
        Action      = local.service_actions
        NotResource = local.table_arns
      },
    ]
  })

  # Each table's own policy: it grants nothing, and refuses every principal but the service's role.
  table_policies = [for arn in local.table_arns : jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NoLockToAnyoneElse"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.service_actions
        Resource  = arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arn } }
      },
      {
        Sid       = "OneItemAtATime"
        Effect    = "Deny"
        Principal = "*"
        Action    = [for a in local.bulk_actions : a if !startswith(a, "dynamodb:PartiQL")]
        Resource  = arn
      },
    ]
  })]

  # The account guard: a service control policy the management account attaches to the environment's account. The
  # account's own administrators (the workload's apply role has AdministratorAccess) could rewrite a table's policy or
  # the role. This holds from outside the account, for the administering role as well where it names no exception.
  guard_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # No exception, the administering role included.
        Sid      = "LocksKeepNoHistoryAndAreNeverListed"
        Effect   = "Deny"
        Action   = concat(local.history_actions, local.bulk_actions)
        Resource = concat(local.table_arns, [for a in local.table_arns : "${a}/*"])
      },
      {
        Sid       = "LocksReadAndWrittenOnlyByTheService"
        Effect    = "Deny"
        Action    = local.service_actions
        Resource  = local.table_arns
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.role_arn } }
      },
      {
        Sid       = "TablePoliciesChangedOnlyByTheAdministeringRole"
        Effect    = "Deny"
        Action    = local.policy_actions
        Resource  = local.table_arns
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      {
        Sid      = "RoleNeverDeletedOrPassed"
        Effect   = "Deny"
        Action   = ["iam:DeleteRole", "iam:PassRole"]
        Resource = local.role_arn
      },
      {
        Sid       = "RoleChangedOnlyByTheAdministeringRole"
        Effect    = "Deny"
        Action    = local.role_actions
        Resource  = local.role_arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
    ]
  })
}
