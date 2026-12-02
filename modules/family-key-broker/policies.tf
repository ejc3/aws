# Every policy here is built from the module's inputs alone (and the keys' ARNs, for the role's guard), never
# from another resource attribute, so scripts/test-family-key-broker.py renders this one block with Terraform's
# own console and checks who may do what, offline. Keep it that way: no resource or data source in this block.
locals {
  role_name         = "${var.name}-key-broker"
  guard_rule_name   = "${var.name}-key-guard"
  broker_role_arn   = "arn:aws:iam::${var.account_id}:role/${local.role_name}"
  issuer_host_path  = trimprefix(var.federation.issuer_url, "https://")
  oidc_provider_arn = "arn:aws:iam::${var.account_id}:oidc-provider/${local.issuer_host_path}"

  # What the administering role may do. Nothing here uses the key, deletes it or disables it.
  key_admin_read_actions = [
    "kms:DescribeKey",
    "kms:GetKeyPolicy",
    "kms:GetKeyRotationStatus",
    "kms:ListKeyPolicies",
    "kms:ListKeyRotations",
    "kms:ListResourceTags",
  ]
  key_admin_write_actions = [
    "kms:CancelKeyDeletion",
    "kms:CreateAlias",
    "kms:DeleteAlias",
    "kms:EnableKey",
    "kms:EnableKeyRotation",
    "kms:PutKeyPolicy",
    "kms:TagResource",
    "kms:UntagResource",
    "kms:UpdateAlias",
    "kms:UpdateKeyDescription",
  ]
  # Refused to every other principal. Reads are not: AWS Config and IAM Access Analyzer read key policies.
  key_admin_only_actions = concat(local.key_admin_write_actions, [
    "kms:DisableKeyRotation",
    "kms:ReplicateKey",
    "kms:RotateKeyOnDemand",
    "kms:UpdatePrimaryRegion",
  ])
  # Only the broker may use the key, and only for these two.
  broker_actions = ["kms:Decrypt", "kms:Encrypt"]
  key_use_actions = [
    "kms:Decrypt",
    "kms:Encrypt",
    "kms:GenerateDataKey*",
    "kms:ReEncrypt*",
  ]

  # One statement list for both keys. The replica's policy differs only in having no replication grant:
  # a replica cannot be replicated. KMS never copies a key policy between Regions, so both are written.
  key_statements = {
    for role in ["primary", "replica"] : role => concat(
      [
        {
          Sid       = "AdministerWithoutUse"
          Effect    = "Allow"
          Principal = { AWS = var.key_admin_role_arn }
          Action    = concat(local.key_admin_read_actions, local.key_admin_write_actions)
          Resource  = "*"
        },
        {
          # The root keys only: services/identity's kmsWrapper sends this one context key with every call.
          # A string condition on the value fails when the context is absent; ForAllValues refuses extra keys.
          Sid       = "BrokerWrapsAndUnwrapsRootKeys"
          Effect    = "Allow"
          Principal = { AWS = local.broker_role_arn }
          Action    = local.broker_actions
          Resource  = "*"
          Condition = {
            StringLike                  = { "kms:EncryptionContext:${var.encryption_context.key}" = var.encryption_context.value_patterns }
            "ForAllValues:StringEquals" = { "kms:EncryptionContextKeys" = [var.encryption_context.key] }
          }
        },
      ],
      role == "primary" && var.replica_region != null ? [{
        Sid       = "ReplicateOnlyToTheRecoveryRegion"
        Effect    = "Allow"
        Principal = { AWS = var.key_admin_role_arn }
        Action    = "kms:ReplicateKey"
        Resource  = "*"
        Condition = { StringEquals = { "kms:ReplicaRegion" = var.replica_region } }
      }] : [],
      [
        {
          # No exception for any principal, the administering role included. Deleting or disabling the key
          # takes a reviewed change that first removes this statement, and PutKeyPolicy pages the owner.
          Sid       = "NeverDeletedOrDisabled"
          Effect    = "Deny"
          Principal = "*"
          Action    = ["kms:DisableKey", "kms:ScheduleKeyDeletion"]
          Resource  = "*"
        },
        {
          # No grants: no AWS service (RDS, Backup, S3) and no other principal can use this key through one.
          # The database's recovery points are encrypted under keys of their own.
          Sid       = "NoGrants"
          Effect    = "Deny"
          Principal = "*"
          Action    = "kms:CreateGrant"
          Resource  = "*"
        },
        {
          Sid       = "NoUseButTheBroker"
          Effect    = "Deny"
          Principal = "*"
          Action    = local.key_use_actions
          Resource  = "*"
          Condition = { ArnNotEquals = { "aws:PrincipalArn" = local.broker_role_arn } }
        },
        {
          Sid       = "NoAdministrationButTheAdministeringRole"
          Effect    = "Deny"
          Principal = "*"
          Action    = local.key_admin_only_actions
          Resource  = "*"
          Condition = { ArnNotEquals = { "aws:PrincipalArn" = var.key_admin_role_arn } }
        },
        {
          Sid       = "NoReplicaOutsideTheRecoveryRegion"
          Effect    = "Deny"
          Principal = "*"
          Action    = "kms:ReplicateKey"
          Resource  = "*"
          Condition = var.replica_region == null ? null : { StringNotEquals = { "kms:ReplicaRegion" = var.replica_region } }
        },
      ],
    )
  }
  key_policies = {
    for role, statements in local.key_statements : role => jsonencode({
      Version   = "2012-10-17"
      Statement = [for s in statements : { for k, v in s : k => v if v != null }]
    })
  }

  # The broker role: assumable only with a token from the federation issuer, for this audience and subject.
  trust_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "FederationIssuerOnly"
      Effect    = "Allow"
      Principal = { Federated = local.oidc_provider_arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.issuer_host_path}:aud" = var.federation.audience
          "${local.issuer_host_path}:sub" = var.federation.subject
        }
      }
    }]
  })

  # The role holds no allow of its own: the key policies are the grant. This guard keeps it to those two calls on
  # its own keys, whatever is attached to it later. local.key_arns is main.tf's (the keys' ARNs); the offline test
  # gives it fixture ARNs.
  broker_guard_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "NothingElse"
        Effect    = "Deny"
        NotAction = local.broker_actions
        Resource  = "*"
      },
      {
        Sid         = "NoOtherKey"
        Effect      = "Deny"
        Action      = local.broker_actions
        NotResource = local.key_arns
      },
    ]
  })

  # The alarm: any attempt, allowed or refused, to delete, disable or re-policy a key in the account's Region.
  # The pattern names no key, so a refused call that CloudTrail records without the key's ARN still matches.
  guard_event_names = [
    "CancelKeyDeletion",
    "DisableKey",
    "DisableKeyRotation",
    "PutKeyPolicy",
    "ReplicateKey",
    "ScheduleKeyDeletion",
    "UpdatePrimaryRegion",
  ]
  guard_event_pattern = jsonencode({
    source        = ["aws.kms"]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      eventSource = ["kms.amazonaws.com"]
      eventName   = local.guard_event_names
    }
  })
  primary_default_bus_arn = "arn:aws:events:${var.primary_region}:${var.account_id}:event-bus/default"
  replica_guard_rule_arn  = var.replica_region == null ? null : "arn:aws:events:${var.replica_region}:${var.account_id}:rule/${local.guard_rule_name}"
  # EventBridge is regional: the replica Region's rule sends its events to the primary Region's default bus,
  # where the primary rule (whose pattern names no Region) passes them to the topic.
  forward_trust_policy = var.replica_region == null ? null : jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.account_id }
        ArnEquals    = { "aws:SourceArn" = local.replica_guard_rule_arn }
      }
    }]
  })
  forward_policy = var.replica_region == null ? null : jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "events:PutEvents"
      Resource = local.primary_default_bus_arn
    }]
  })
}
