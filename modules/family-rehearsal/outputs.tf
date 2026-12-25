# What the rehearsal directory is configured with (dolphin-labs services/identity/wrangler.jsonc, env.rehearsal). No credentials.
output "rehearsal" {
  value = {
    AWS_FEDERATION_ISSUER    = var.federation.issuer_url
    AWS_FEDERATION_AUDIENCE  = var.federation.audience
    AWS_FEDERATION_SUBJECT   = var.federation.subjects.broker
    AWS_KMS_ROLE_ARN         = local.role_arns.key-broker
    AWS_KMS_PRIMARY_ARN      = local.key_arns.wrap
    AWS_KMS_FIND_PRIMARY_ARN = local.key_arns.find
    AWS_KMS_TOPOLOGY         = "primary"
    AWS_LOCKS_ROLE_ARN       = local.role_arns.key-locks
    AWS_LOCKS_TABLE          = local.table_name
    AWS_LOCKS_REGIONS        = "${var.regions.first},${var.regions.second}"
    copies = {
      role_arn       = local.role_arns.copier
      subject        = var.federation.subjects.copier
      bucket         = local.bucket
      region         = var.regions.first
      log_group      = local.log_group
      log_stream     = local.log_stream
      seal_key_arn   = local.key_arns.seal
      public_key_pem = data.aws_kms_public_key.seal.public_key_pem
    }
  }
}

# What modules/family-recovery-key takes as `rehearsal`, but for the task.
output "restored" {
  value = { bucket = local.bucket, log_group = local.log_group, lock_tables = local.table_arns, sealing_key = local.key_arns.seal, wrapping_key = local.key_arns.wrap }
}
