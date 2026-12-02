mock_provider "aws" {}
mock_provider "aws" { alias = "backup_recovery" }
mock_provider "aws" { alias = "prod" }
mock_provider "aws" { alias = "prod_recovery" }

variables {
  production_account_id = "111122223333"
  backup_account_id     = "444455556666"
  bootstrap_role_name   = "ExampleBootstrap"
  primary_region        = "us-west-1"
  recovery_region       = "us-west-2"
}

run "automated_backups_use_the_approved_recovery_key" {
  command = plan

  variables {
    enable_rds_replication = true
    rds_storage_keys = {
      primary_arn  = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      recovery_arn = "arn:aws:kms:us-west-2:111122223333:key/mrk-approved-db"
    }
  }

  override_data {
    target = data.aws_db_instance.production[0]
    values = {
      engine                  = "postgres"
      multi_az                = true
      storage_encrypted       = true
      kms_key_id              = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      db_instance_arn         = "arn:aws:rds:us-west-1:111122223333:db:family-prod"
      backup_retention_period = 7
    }
  }

  assert {
    condition = (
      aws_db_instance_automated_backups_replication.production[0].retention_period == 7 &&
      aws_db_instance_automated_backups_replication.production[0].source_db_instance_arn == "arn:aws:rds:us-west-1:111122223333:db:family-prod" &&
      aws_db_instance_automated_backups_replication.production[0].kms_key_id == "arn:aws:kms:us-west-2:111122223333:key/mrk-approved-db"
    )
    error_message = "The additional AWS-managed recovery point uses the production instance and approved recovery-region key."
  }
}

run "replication_refuses_a_key_from_the_backup_account" {
  command = plan

  variables {
    enable_rds_replication = true
    rds_storage_keys = {
      primary_arn  = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      recovery_arn = "arn:aws:kms:us-west-2:444455556666:key/mrk-primary-dump"
    }
  }

  expect_failures = [var.rds_storage_keys]
}

run "replication_refuses_the_wrong_source_storage_key" {
  command = plan

  variables {
    enable_rds_replication = true
    rds_storage_keys = {
      primary_arn  = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      recovery_arn = "arn:aws:kms:us-west-2:111122223333:key/mrk-approved-db"
    }
  }

  override_data {
    target = data.aws_db_instance.production[0]
    values = {
      engine                  = "postgres"
      multi_az                = true
      storage_encrypted       = true
      kms_key_id              = "arn:aws:kms:us-west-1:111122223333:key/unapproved-storage"
      db_instance_arn         = "arn:aws:rds:us-west-1:111122223333:db:family-prod"
      backup_retention_period = 7
    }
  }

  expect_failures = [aws_db_instance_automated_backups_replication.production]
}
