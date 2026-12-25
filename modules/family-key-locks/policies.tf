# Every policy here is built from the module's inputs alone, so scripts/test-family-key-locks.py renders this one block
# with Terraform's own console and checks who may do what, offline. Keep it that way: no resource or data source here.
locals {
  table_name = "${var.name}-key-locks"
  role_name  = "${var.name}-key-locks"
  role_arn   = "arn:aws:iam::${var.account_id}:role/${local.role_name}"
  table_arns = [for r in [var.regions.first, var.regions.second] : "arn:aws:dynamodb:${r}:${var.account_id}:table/${local.table_name}"]
  # and any index or stream they could have
  tables_and_parts = concat(local.table_arns, [for a in local.table_arns : "${a}/*"])
  issuer           = split(":oidc-provider/", var.federation.oidc_provider_arn)[1]

  # What the service does (dolphin-labs services/identity/src/locks.ts): one item at a time, and it never deletes.
  # IAM cannot tell a wipe, which puts a marker, from a write of a lock: the service's own condition on every write of
  # a lock keeps it from writing over a marker.
  service_actions = ["dynamodb:GetItem", "dynamodb:PutItem"]

  # All that anyone may ever do to a table, and most of it only to make it and describe it. The guard refuses every other
  # call, one AWS adds later included: reading or changing more than one item (a scan, a batch, a transaction's
  # condition check, which can return an item), removing one, and whatever keeps, copies or reports items: a stream, a
  # backup, recovery, an export, a replica, an expiry, contributor insights. UpdateTable is among the refused, and with it
  # turning off deletion protection.
  table_actions = concat(local.service_actions, local.policy_actions, [
    "dynamodb:CreateTable",
    "dynamodb:DescribeContinuousBackups",
    "dynamodb:DescribeTable",
    "dynamodb:DescribeTimeToLive",
    "dynamodb:GetResourcePolicy",
    "dynamodb:ListTagsOfResource",
    "dynamodb:TagResource",
    "dynamodb:UntagResource",
  ])
  # The same for items in each table's own policy, named one by one.
  bulk_actions = [
    "dynamodb:BatchGetItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:ConditionCheckItem",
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

  # A whole restore, which runs in the account of the copies (var.restore), from its own network and only in a session that an approval made. A restore names its new locks by the
  # number of the new pair (`lr3_...`, services/identity/restore), the service its own `l_...`. The session holds the one number that was approved (modules/family-recovery-key).
  # A condition on the names or the fields is also true of a request that has none, so each says beside it that there have to be some.
  restore_role  = var.restore == null ? [] : [var.restore.role_arn]
  only_these    = jsondecode(var.restore == null ? jsonencode(local.role_arn) : jsonencode(concat([local.role_arn], local.restore_role)))
  restore_locks = ["lr*"]
  restore_from  = { StringLike = { "aws:SourceIdentity" = "approval-*" }, StringEquals = { "aws:SourceVpc" = try(var.restore.vpc, "none") } }
  restore_allows = { for arn in local.table_arns : arn => [for statement in [
    {
      Sid       = "ARestoreReadsAndWritesItsOwnNewLocks"
      Effect    = "Allow"
      Principal = { AWS = local.restore_role }
      Action    = local.service_actions
      Resource  = arn
      Condition = merge(local.restore_from, { "ForAllValues:StringLike" = { "dynamodb:LeadingKeys" = local.restore_locks }, Null = { "dynamodb:LeadingKeys" = "false" } })
    },
    {
      # Whether there is a marker, and never a lock: that is how it's known what was deleted. A request that names nothing gets the whole row, and AWS may count the row's own id as named:
      # Select tells it apart, which AWS sets to ALL_ATTRIBUTES then.
      Sid       = "ARestoreSeesWhichLocksWereWiped"
      Effect    = "Allow"
      Principal = { AWS = local.restore_role }
      Action    = "dynamodb:GetItem"
      Resource  = arn
      Condition = merge(local.restore_from, {
        StringEquals                = merge(local.restore_from.StringEquals, { "dynamodb:Select" = "SPECIFIC_ATTRIBUTES" })
        "ForAllValues:StringEquals" = { "dynamodb:Attributes" = ["id", "wipedAt"] }
        Null                        = { "dynamodb:Attributes" = "false" }
      })
    },
    {
      Sid       = "NoRestoreWritesOverALockInUse"
      Effect    = "Deny"
      Principal = "*"
      Action    = "dynamodb:PutItem"
      Resource  = arn
      Condition = { ArnEquals = { "aws:PrincipalArn" = local.restore_role }, "ForAnyValue:StringNotLike" = { "dynamodb:LeadingKeys" = local.restore_locks } }
    },
  ] : statement if var.restore != null] }

  # Each table's own policy: it grants the service nothing, and refuses every principal but its role, and a restore's while there is one.
  table_policies = [for arn in local.table_arns : jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid       = "NoLockToAnyoneElse"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.service_actions
        Resource  = arn
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.only_these } }
      },
      {
        Sid       = "OneItemAtATime"
        Effect    = "Deny"
        Principal = "*"
        Action    = local.bulk_actions
        Resource  = arn
      },
    ], local.restore_allows[arn])
  })]

  # The account guard: a service control policy the management account attaches to the environment's account. The
  # account's own administrators (the workload's apply role has AdministratorAccess) could rewrite a table's policy or
  # the role. This holds from outside the account, for the administering role as well where it names no exception.
  guard_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # No exception, the administering role included.
        Sid       = "NothingElseIsDoneToALockTable"
        Effect    = "Deny"
        NotAction = local.table_actions
        Resource  = local.tables_and_parts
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
        Resource  = local.tables_and_parts
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.admin_role_arn } }
      },
      {
        # Its trust is set when it is made. Whoever could change it could become the service.
        Sid      = "RoleNeverDeletedPassedOrTrustedToAnother"
        Effect   = "Deny"
        Action   = ["iam:DeleteRole", "iam:PassRole", "iam:UpdateAssumeRolePolicy"]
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

  # A resource control policy on the same account. The guard binds this account's own principals only, and a table's
  # policy could let in another account's: the administering role may write one. This refuses every principal that is not
  # of this account, whatever a table's policy says. AWS exempts roles it links to its own services, and those of this
  # account the guard does not bind either: the tables' own policies refuse them every read and write.
  outsiders_policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Sid       = "NoLockTableToAnotherAccount"
      Effect    = "Deny"
      Principal = "*"
      Action    = "dynamodb:*"
      Resource  = local.tables_and_parts
      Condition = merge({ StringNotEquals = { "aws:PrincipalAccount" = var.account_id } }, { for operator, role in { ArnNotEquals = { "aws:PrincipalArn" = local.restore_role } } : operator => role if var.restore != null })
      }], [for statement in [
      {
        # Whatever a table's policy says: only a call that names one lock, and no write over one of the service's.
        Sid       = "ARestoreNamesOneLock"
        Effect    = "Deny"
        Principal = "*"
        Action    = "dynamodb:*"
        Resource  = local.tables_and_parts
        Condition = { ArnEquals = { "aws:PrincipalArn" = local.restore_role }, Null = { "dynamodb:LeadingKeys" = "true" } }
      },
      {
        Sid       = "AndWritesOverNoneInUse"
        Effect    = "Deny"
        Principal = "*"
        Action    = ["dynamodb:DeleteItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
        Resource  = local.tables_and_parts
        Condition = { ArnEquals = { "aws:PrincipalArn" = local.restore_role }, "ForAnyValue:StringNotLike" = { "dynamodb:LeadingKeys" = local.restore_locks } }
      },
    ] : statement if var.restore != null])
  })
}
