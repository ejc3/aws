mock_provider "aws" {
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::444455556666:role/example" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-west-1:444455556666:function:example" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-west-1:444455556666:rule/example" }
  }
}
mock_provider "aws" { alias = "backup_recovery" }
mock_provider "aws" { alias = "prod" }
mock_provider "aws" { alias = "prod_recovery" }

variables {
  restorers = {
    role_arn      = "arn:aws:iam::777788889999:role/example-admin"
    instance_arns = ["arn:aws:ec2:us-west-1:777788889999:instance/i-0123456789abcdef0"]
  }
  alarm_topic_arn       = "arn:aws:sns:us-west-1:444455556666:example-alerts"
  production_account_id = "111122223333"
  backup_account_id     = "444455556666"
  bootstrap_role_name   = "ExampleBootstrap"
  primary_region        = "us-west-1"
  recovery_region       = "us-west-2"
}

override_resource {
  target = aws_iam_role.dump_replication
  values = { arn = "arn:aws:iam::444455556666:role/family-backup-s3-replication" }
}

override_resource {
  target = aws_kms_key.dump
  values = { arn = "arn:aws:kms:us-west-1:444455556666:key/mrk-primary-dump" }
}

override_resource {
  target = aws_kms_replica_key.dump
  values = { arn = "arn:aws:kms:us-west-2:444455556666:key/mrk-primary-dump" }
}

override_resource {
  target = aws_db_instance_automated_backups_replication.production[0]
  values = { id = "arn:aws:rds:us-west-2:111122223333:auto-backup:ab-example" }
}

run "automated_backups_use_the_approved_recovery_key" {
  command = apply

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
      aws_db_instance_automated_backups_replication.production[0].kms_key_id == "arn:aws:kms:us-west-2:111122223333:key/mrk-approved-db" &&
      output.recovery.rds_replicated_backup_arn == "arn:aws:rds:us-west-2:111122223333:auto-backup:ab-example"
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

run "replication_refuses_a_standalone_instance" {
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
      multi_az                = false
      storage_encrypted       = true
      kms_key_id              = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      db_instance_arn         = "arn:aws:rds:us-west-1:111122223333:db:family-prod"
      backup_retention_period = 7
    }
  }

  expect_failures = [aws_db_instance_automated_backups_replication.production]
}

run "replication_refuses_unencrypted_storage" {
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
      storage_encrypted       = false
      kms_key_id              = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      db_instance_arn         = "arn:aws:rds:us-west-1:111122223333:db:family-prod"
      backup_retention_period = 7
    }
  }

  expect_failures = [aws_db_instance_automated_backups_replication.production]
}

run "replication_refuses_another_engine" {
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
      engine                  = "mysql"
      multi_az                = true
      storage_encrypted       = true
      kms_key_id              = "arn:aws:kms:us-west-1:111122223333:key/mrk-approved-db"
      db_instance_arn         = "arn:aws:rds:us-west-1:111122223333:db:family-prod"
      backup_retention_period = 7
    }
  }

  expect_failures = [aws_db_instance_automated_backups_replication.production]
}

run "replication_refuses_a_different_source_retention" {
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
      backup_retention_period = 6
    }
  }

  expect_failures = [aws_db_instance_automated_backups_replication.production]
}
