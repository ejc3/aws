# The identity broker's AWS side for one Family environment (dolphin-labs docs/family/ENCRYPTION.md 5.3,
# PRODUCTION.md A7): a multi-Region KMS key that wraps the identity instance's root keys, its replica in the
# recovery Region (production only), and the one role allowed to use them, assumable only with a token
# from the instance's own federation issuer. The key is never deleted or disabled by any principal; the
# alarm covers both Regions. No grant, no AWS service and no other role can use the key: the database's
# recovery points are encrypted under keys of their own.

data "aws_caller_identity" "primary" {
  provider = aws.primary
}
data "aws_region" "primary" {
  provider = aws.primary
}
data "aws_caller_identity" "replica" {
  count    = var.replica_region == null ? 0 : 1
  provider = aws.replica
}
data "aws_region" "replica" {
  count    = var.replica_region == null ? 0 : 1
  provider = aws.replica
}

locals {
  tags = { Purpose = "${var.name}-key-broker", Managed = "terraform" }
}

# ------------------------------------------------------------------------------------------ federation
# IAM fetches the issuer's TLS certificate when the provider is created (no thumbprint is given), so the
# issuer must already serve its discovery document and keys: K1 deploys it before this is applied.
resource "aws_iam_openid_connect_provider" "federation" {
  provider       = aws.primary
  url            = var.federation.issuer_url
  client_id_list = [var.federation.audience]
  tags           = local.tags
  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.primary.account_id == var.account_id && data.aws_region.primary.region == var.primary_region
      error_message = "aws.primary must be ${var.primary_region} in account_id."
    }
  }
}

resource "aws_iam_role" "broker" {
  provider             = aws.primary
  name                 = local.role_name
  description          = "${var.name}: the identity broker's only path to its KMS keys, Encrypt and Decrypt of root keys (ejc3/aws modules/family-key-broker)."
  max_session_duration = 3600
  assume_role_policy   = local.trust_policy
  tags                 = local.tags
  depends_on           = [aws_iam_openid_connect_provider.federation]
}

# The role's guard (policies.tf): nothing but Encrypt and Decrypt, on its own keys only.
resource "aws_iam_role_policy" "broker_guard" {
  provider = aws.primary
  name     = "only-the-broker-keys"
  role     = aws_iam_role.broker.id
  policy   = local.broker_guard_policy
}

# ------------------------------------------------------------------------------------------ keys
resource "aws_kms_key" "primary" {
  provider                           = aws.primary
  description                        = "${var.name}: wraps the identity broker's root keys. Never deleted (ejc3/aws modules/family-key-broker)."
  key_usage                          = "ENCRYPT_DECRYPT"
  customer_master_key_spec           = "SYMMETRIC_DEFAULT"
  multi_region                       = true
  enable_key_rotation                = true
  deletion_window_in_days            = 30
  is_enabled                         = true
  bypass_policy_lockout_safety_check = false
  policy                             = local.key_policies.primary
  tags                               = local.tags
  # KMS refuses a policy that names a principal that does not exist yet.
  depends_on = [aws_iam_role.broker]
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_kms_alias" "primary" {
  provider      = aws.primary
  name          = "alias/${local.role_name}"
  target_key_id = aws_kms_key.primary.key_id
}

resource "aws_kms_replica_key" "replica" {
  count                              = var.replica_region == null ? 0 : 1
  provider                           = aws.replica
  primary_key_arn                    = aws_kms_key.primary.arn
  description                        = "${var.name}: replica of the broker's key in the recovery Region. Never deleted (ejc3/aws modules/family-key-broker)."
  deletion_window_in_days            = 30
  enabled                            = true
  bypass_policy_lockout_safety_check = false
  policy                             = local.key_policies.replica
  tags                               = local.tags
  lifecycle {
    prevent_destroy = true
    precondition {
      condition     = data.aws_caller_identity.replica[0].account_id == var.account_id && data.aws_region.replica[0].region == var.replica_region
      error_message = "aws.replica must be ${coalesce(var.replica_region, "-")} in account_id."
    }
  }
}

resource "aws_kms_alias" "replica" {
  count         = var.replica_region == null ? 0 : 1
  provider      = aws.replica
  name          = "alias/${local.role_name}"
  target_key_id = aws_kms_replica_key.replica[0].key_id
}

locals {
  key_arns = concat([aws_kms_key.primary.arn], aws_kms_replica_key.replica[*].arn)
}

# ------------------------------------------------------------------------------------------ alarm
resource "aws_cloudwatch_event_rule" "guard_primary" {
  count         = var.alarm_topic_arn == null ? 0 : 1
  provider      = aws.primary
  name          = local.guard_rule_name
  description   = "Pages the owner on any attempt to delete, disable or re-policy a KMS key, in this Region or forwarded from the recovery Region (ejc3/aws modules/family-key-broker)."
  event_pattern = local.guard_event_pattern
  tags          = local.tags
}

resource "aws_cloudwatch_event_target" "guard_primary" {
  count     = var.alarm_topic_arn == null ? 0 : 1
  provider  = aws.primary
  rule      = aws_cloudwatch_event_rule.guard_primary[0].name
  target_id = "alarm-topic"
  arn       = var.alarm_topic_arn
}

resource "aws_iam_role" "guard_forward" {
  count              = var.replica_region == null ? 0 : 1
  provider           = aws.primary
  name               = "${local.guard_rule_name}-forward"
  description        = "Lets the recovery Region's key guard rule send its events to the primary Region's default bus."
  assume_role_policy = local.forward_trust_policy
  tags               = local.tags
}

resource "aws_iam_role_policy" "guard_forward" {
  count    = var.replica_region == null ? 0 : 1
  provider = aws.primary
  name     = "put-events-on-the-primary-default-bus"
  role     = aws_iam_role.guard_forward[0].id
  policy   = local.forward_policy
}

resource "aws_cloudwatch_event_rule" "guard_replica" {
  count         = var.replica_region == null ? 0 : 1
  provider      = aws.replica
  name          = local.guard_rule_name
  description   = "Sends any attempt to delete, disable or re-policy a KMS key in this Region to the primary Region's guard (ejc3/aws modules/family-key-broker)."
  event_pattern = local.guard_event_pattern
  tags          = local.tags
}

resource "aws_cloudwatch_event_target" "guard_replica" {
  count      = var.replica_region == null ? 0 : 1
  provider   = aws.replica
  rule       = aws_cloudwatch_event_rule.guard_replica[0].name
  target_id  = "primary-region-bus"
  arn        = local.primary_default_bus_arn
  role_arn   = aws_iam_role.guard_forward[0].arn
  depends_on = [aws_iam_role_policy.guard_forward]
}
